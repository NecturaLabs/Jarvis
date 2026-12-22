//! WebSockets (RFC 6455), as a server has them: messages in, texts out.
//!
//! By hand, because what a message takes is counted while it comes. No extension is offered.

use std::{io, time::Duration};

use aws_lc_rs::digest::{SHA1_FOR_LEGACY_USE_ONLY, digest};
use base64::{Engine as _, prelude::BASE64_STANDARD};
use bytes::{Buf as _, BufMut as _, BytesMut};
use tokio::{
    io::{AsyncRead, AsyncReadExt as _, AsyncWrite, AsyncWriteExt as _},
    time::timeout,
};

const VERSION: &str = "13";
/// What RFC 6455 has a server add to a client's key before it hashes both.
const WITH_THE_KEY: &str = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
const KEY: usize = 16;
/// The most that is read at once, and kept of a client that is not listened to.
const PIECE: usize = 16 * 1024;
/// How long a client may take nothing.
const STALL: Duration = Duration::from_secs(30);
/// How long one that was told why its socket ends may take to end it too.
const GOODBYE: Duration = Duration::from_secs(2);
const LAST: u8 = 0x80;
const MASKED: u8 = 0x80;
/// Why a socket ends, by the codes of RFC 6455.
pub const NORMAL: u16 = 1000;
const NOT_THE_PROTOCOL: u16 = 1002;
pub const NO_TEXT: u16 = 1007;

const MORE: u8 = 0;
const TEXT: u8 = 1;
const BINARY: u8 = 2;
const CLOSE: u8 = 8;
const PING: u8 = 9;
const PONG: u8 = 10;

/// The client left or broke the rules: there is nobody to tell anything.
#[derive(Debug, PartialEq)]
pub struct Gone;

impl<E: Into<io::Error>> From<E> for Gone {
    fn from(_: E) -> Self {
        Self
    }
}

/// The answer to the key of a handshake, or `None` when the headers are no plain one. `header` gives
/// the only value of a name.
pub fn accept(header: impl Fn(&str) -> Option<String>) -> Option<String> {
    let has = |name: &str, wanted: &str| {
        let mut words = header(name).into_iter();
        words.any(|words| {
            words
                .split(',')
                .any(|word| word.trim().eq_ignore_ascii_case(wanted))
        })
    };
    let key = header("sec-websocket-key")?;
    let is_key = BASE64_STANDARD.decode(&key).ok()?.len() == KEY;
    let is_upgrade = has("upgrade", "websocket") && has("connection", "upgrade");
    if !is_key || !is_upgrade || header("sec-websocket-version")? != VERSION {
        return None;
    }
    let both = key + WITH_THE_KEY;
    let hashed = digest(&SHA1_FOR_LEGACY_USE_ONLY, both.as_bytes());
    Some(BASE64_STANDARD.encode(hashed))
}

/// A part of a message.
#[derive(Debug, PartialEq)]
pub struct Piece {
    pub bytes: BytesMut,
    pub is_text: bool,
    /// Whether the message ends with it.
    pub is_last: bool,
}

/// The rest of the frame that is being read.
struct Frame {
    is_last: bool,
    left: u64,
    mask: [u8; 4],
}

/// The end of a client's socket. Whoever stops waiting for one of its methods may call it again.
pub struct Socket<S> {
    client: S,
    read: BytesMut,
    /// Whole frames that are still to be sent.
    out: BytesMut,
    is_flushed: bool,
    frame: Option<Frame>,
    /// Whether a message is under way, and is text.
    message: Option<bool>,
    /// The client said goodbye, or was told that it broke a rule.
    is_over: bool,
}

impl<S: AsyncRead + AsyncWrite + Unpin> Socket<S> {
    /// Takes up a client whose handshake is answered with `accept`. `read` is what it sent since.
    pub fn new(client: S, read: BytesMut, accept: &str) -> Self {
        let hello = format!(
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\
             Sec-WebSocket-Accept: {accept}\r\n\r\n"
        );
        Self {
            client,
            read,
            out: hello.as_bytes().into(),
            is_flushed: true,
            frame: None,
            message: None,
            is_over: false,
        }
    }

    /// The next piece of a message. Pings are answered on the way.
    pub async fn piece(&mut self) -> Result<Piece, Gone> {
        loop {
            let piece = self.take().unwrap_or_else(|_| {
                self.put(CLOSE, &NOT_THE_PROTOCOL.to_be_bytes());
                self.is_over = true;
                None
            });
            self.flush().await?;
            match piece {
                _ if self.is_over => return Err(Gone),
                Some(piece) => return Ok(piece),
                None => self.fill().await?,
            }
        }
    }

    /// How much of the message is still to come, once its last frame has begun.
    pub fn missing(&self) -> Option<usize> {
        let last = self.frame.as_ref().filter(|frame| frame.is_last)?;
        Some(usize::try_from(last.left).unwrap_or(usize::MAX))
    }

    /// Waits until the client is gone, without a look at what it says.
    pub async fn left(&mut self) {
        while self.flush().await.is_ok() {
            if self.read.len() >= PIECE {
                return std::future::pending().await; // it comes after what is under way
            }
            if self.fill().await.is_err() {
                return;
            }
        }
    }

    /// Adds a message to what the next wait, or `flush`, sends.
    pub fn say(&mut self, text: &str) {
        self.put(TEXT, text.as_bytes());
    }

    /// Sends all that was said.
    pub async fn flush(&mut self) -> Result<(), Gone> {
        while !self.out.is_empty() {
            self.is_flushed = false;
            let sent = timeout(STALL, self.client.write_buf(&mut self.out)).await?;
            if sent? == 0 {
                return Err(Gone);
            }
        }
        if !self.is_flushed {
            timeout(STALL, self.client.flush()).await??;
            self.is_flushed = true;
        }
        Ok(())
    }

    /// Ends the socket and tells the client why, in a code and in words.
    pub async fn close(mut self, code: u16, why: &str) {
        self.put(CLOSE, &[&code.to_be_bytes(), why.as_bytes()].concat());
        if self.flush().await.is_ok() && self.client.shutdown().await.is_ok() {
            // A connection that ends with something unread may lose what was said last.
            let mut dropped = [0; 1024];
            let rest = async { while let Ok(1..) = self.client.read(&mut dropped).await {} };
            let _ = timeout(GOODBYE, rest).await;
        }
    }

    async fn fill(&mut self) -> Result<(), Gone> {
        self.read.reserve(PIECE);
        match self.client.read_buf(&mut self.read).await? {
            0 => Err(Gone),
            _ => Ok(()),
        }
    }

    fn put(&mut self, kind: u8, payload: &[u8]) {
        self.out.reserve(payload.len() + 10);
        self.out.put_u8(LAST | kind);
        match payload.len() {
            length @ ..=125 => self.out.put_u8(length as u8),
            length @ ..=0xffff => {
                self.out.put_u8(126);
                self.out.put_u16(length as u16);
            }
            length => {
                self.out.put_u8(127);
                self.out.put_u64(length as u64);
            }
        }
        self.out.extend_from_slice(payload);
    }

    /// The next piece in what was read, or `None` when more must be read first.
    fn take(&mut self) -> Result<Option<Piece>, Gone> {
        while !self.is_over {
            if let Some(frame) = &mut self.frame {
                if frame.left > 0 && self.read.is_empty() {
                    return Ok(None);
                }
                let here = usize::try_from(frame.left).unwrap_or(usize::MAX);
                let mut bytes = self.read.split_to(here.min(self.read.len()));
                unmask(&mut bytes, &mut frame.mask);
                frame.left -= bytes.len() as u64;
                let is_whole = frame.left == 0;
                let is_last = is_whole && frame.is_last;
                let is_text = self.message == Some(true);
                if is_whole {
                    self.frame = None;
                }
                if is_last {
                    self.message = None;
                }
                return Ok(Some(Piece {
                    bytes,
                    is_text,
                    is_last,
                }));
            }
            if !self.head()? {
                return Ok(None);
            }
        }
        Ok(None)
    }

    /// Reads the head of a frame, and all of one that is about the socket itself. False when that is
    /// not here yet.
    fn head(&mut self) -> Result<bool, Gone> {
        let [first, second, rest @ ..] = &self.read[..] else {
            return Ok(false);
        };
        let (is_last, kind, short) = (first & LAST != 0, first & !LAST, second & !MASKED);
        // What is left of `kind` has the bits for extensions, so it is none of these with them.
        let is_known = match kind {
            MORE => self.message.is_some(),
            TEXT | BINARY => self.message.is_none(),
            CLOSE | PING | PONG => is_last && short <= 125,
            _ => false,
        };
        if !is_known || second & MASKED == 0 {
            return Err(Gone);
        }
        let (length, least, size) = match short {
            126 => {
                let long = rest.first_chunk().copied();
                (long.map(|long| u16::from_be_bytes(long).into()), 126, 2)
            }
            127 => {
                let long = rest.first_chunk().copied();
                (long.map(u64::from_be_bytes), 1 << 16, 8)
            }
            short => (Some(short.into()), 0, 0),
        };
        let Some(length) = length else {
            return Ok(false);
        };
        if length < least || length >> 63 != 0 {
            return Err(Gone); // it is written longer than it must be, or too long to be true
        }
        let Some(mask) = rest[size..].first_chunk().copied() else {
            return Ok(false);
        };
        let head = 2 + size + mask.len();
        if kind < CLOSE {
            self.read.advance(head);
            if kind != MORE {
                self.message = Some(kind == TEXT);
            }
            self.frame = Some(Frame {
                is_last,
                left: length,
                mask,
            });
            return Ok(true);
        }
        let length = usize::from(short);
        if self.read.len() < head + length {
            return Ok(false);
        }
        self.read.advance(head);
        let mut said = self.read.split_to(length);
        unmask(&mut said, &mut { mask });
        match kind {
            PING => self.put(PONG, &said),
            CLOSE => {
                self.put(CLOSE, said.get(..2).unwrap_or_default());
                self.is_over = true;
            }
            _ => {}
        }
        Ok(true)
    }
}

/// Takes the mask off a part of a frame, and turns it to where the next part goes on.
fn unmask(bytes: &mut [u8], mask: &mut [u8; 4]) {
    let (fours, rest) = bytes.as_chunks_mut::<4>();
    let whole = u32::from_ne_bytes(*mask);
    for four in fours {
        *four = (u32::from_ne_bytes(*four) ^ whole).to_ne_bytes();
    }
    for (byte, mask) in rest.iter_mut().zip(*mask) {
        *byte ^= mask;
    }
    mask.rotate_left(bytes.len() % 4);
}

#[cfg(test)]
mod tests {
    use tokio::io::{DuplexStream, duplex};

    use super::*;

    const MASK: [u8; 4] = [1, 2, 3, 4];

    fn frame(first: u8, payload: &[u8]) -> Vec<u8> {
        let mut frame = vec![first];
        match payload.len() {
            length @ ..=125 => frame.push(MASKED | length as u8),
            length @ ..=0xffff => {
                frame.push(MASKED | 126);
                frame.extend((length as u16).to_be_bytes());
            }
            length => {
                frame.push(MASKED | 127);
                frame.extend((length as u64).to_be_bytes());
            }
        }
        frame.extend(MASK);
        let mut payload = payload.to_vec();
        unmask(&mut payload, &mut { MASK });
        frame.extend(payload);
        frame
    }

    async fn socket() -> (Socket<DuplexStream>, DuplexStream) {
        let (server, mut client) = duplex(1 << 20);
        let mut socket = Socket::new(server, BytesMut::new(), "x");
        socket.flush().await.unwrap();
        let mut hello = vec![0; 256];
        let length = client.read(&mut hello).await.unwrap();
        assert!(hello[..length].ends_with(b"Sec-WebSocket-Accept: x\r\n\r\n"));
        (socket, client)
    }

    /// Each message that `sent` holds, and whether the client broke a rule or left after them.
    async fn read(sent: &[u8], step: usize) -> Vec<(bool, Vec<u8>)> {
        let (mut socket, mut client) = socket().await;
        let sent = sent.to_vec();
        let sending = tokio::spawn(async move {
            for part in sent.chunks(step) {
                if client.write_all(part).await.is_err() {
                    break;
                }
                tokio::task::yield_now().await;
            }
        });
        let (mut messages, mut message) = (Vec::new(), Vec::new());
        while let Ok(piece) = socket.piece().await {
            message.extend_from_slice(&piece.bytes);
            if piece.is_last {
                messages.push((piece.is_text, std::mem::take(&mut message)));
            }
        }
        sending.abort();
        messages
    }

    #[test]
    fn a_key_is_answered_as_the_rfc_has_it() {
        let accepts = |upgrade: &str, connection: &str, version: &str, key: &str| {
            accept(|name| {
                let value = match name {
                    "upgrade" => upgrade,
                    "connection" => connection,
                    "sec-websocket-version" => version,
                    "sec-websocket-key" => key,
                    _ => return None,
                };
                Some(value.to_owned())
            })
        };
        let key = "dGhlIHNhbXBsZSBub25jZQ==";
        assert_eq!(
            accepts("WebSocket", "keep-alive, Upgrade", "13", key).as_deref(),
            Some("s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
        );
        for (upgrade, connection, version, key) in [
            ("h2c", "Upgrade", "13", key),
            ("websocket", "close", "13", key),
            ("websocket", "Upgrade", "8", key),
            ("websocket", "Upgrade", "13", "c2hvcnQ="),
            ("websocket", "Upgrade", "13", "no key"),
        ] {
            assert_eq!(accepts(upgrade, connection, version, key), None);
        }
        assert_eq!(accept(|_| None), None);
    }

    #[tokio::test]
    async fn messages_are_whole_however_they_are_cut() {
        let long = "é".repeat(100).into_bytes();
        let longer = vec![b'x'; 70_000];
        let sent = [
            frame(LAST | TEXT, b"one"),
            frame(TEXT, b"two "),
            frame(LAST | PING, b"!"),
            frame(MORE, b""),
            frame(LAST | MORE, b"parts"),
            frame(LAST | PONG, b""),
            frame(LAST | TEXT, b""),
            frame(LAST | BINARY, &long),
            frame(LAST | TEXT, &longer),
        ];
        let messages = [
            (true, b"one".to_vec()),
            (true, b"two parts".to_vec()),
            (true, Vec::new()),
            (false, long),
            (true, longer),
        ];
        for step in [1, 2, 3, 7, 1000, 1 << 20] {
            assert_eq!(read(&sent.concat(), step).await, messages, "{step}");
        }
    }

    #[tokio::test]
    async fn a_frame_that_breaks_a_rule_ends_the_socket() {
        let good = frame(LAST | TEXT, b"ok");
        let mut unmasked = good.clone();
        unmasked[1] &= !MASKED;
        for bad in [
            unmasked,
            frame(LAST | 0x40 | TEXT, b"an extension"),
            frame(LAST | MORE, b"of nothing"),
            [frame(TEXT, b""), frame(LAST | TEXT, b"another")].concat(),
            frame(LAST | 3, b"unknown"),
            frame(PING, b"in parts"),
            frame(LAST | PING, &[0; 126]),
            [&[LAST | TEXT, MASKED | 126, 0, 5][..], &MASK, b"small"].concat(),
            [
                &[LAST | TEXT, MASKED | 127, 0, 0, 0, 0, 0, 0, 1, 0][..],
                &MASK,
            ]
            .concat(),
            [
                &[LAST | TEXT, MASKED | 127, 128, 0, 0, 0, 0, 1, 0, 0][..],
                &MASK,
            ]
            .concat(),
        ] {
            let sent = [good.clone(), bad.clone(), good.clone()].concat();
            let read = read(&sent, 1 << 20).await;
            assert_eq!(read[..1], [(true, b"ok".to_vec())], "{bad:?}");
            assert_eq!(read.len(), 1, "{bad:?}");
        }
    }

    #[tokio::test]
    async fn what_is_said_arrives_in_its_order_with_pongs_and_the_goodbye() {
        let (mut socket, mut client) = socket().await;
        client.write_all(&frame(LAST | PING, b"a")).await.unwrap();
        socket.say("one");
        // Nobody waits for it to the end, and nothing is lost or said twice.
        assert!(
            timeout(Duration::from_millis(50), socket.piece())
                .await
                .is_err()
        );
        assert!(
            timeout(Duration::from_millis(50), socket.left())
                .await
                .is_err()
        );
        let long = "x".repeat(70_000);
        socket.say(&long);
        socket.flush().await.unwrap();
        client
            .write_all(&frame(LAST | CLOSE, &[3, 232, b'b']))
            .await
            .unwrap();
        assert_eq!(socket.piece().await, Err(Gone));
        assert_eq!(socket.piece().await, Err(Gone));
        drop(socket);
        let mut heard = Vec::new();
        client.read_to_end(&mut heard).await.unwrap();
        let mut wanted = vec![LAST | TEXT, 3];
        wanted.extend(b"one");
        wanted.extend([LAST | PONG, 1, b'a']);
        wanted.extend([LAST | TEXT, 127, 0, 0, 0, 0, 0, 1, 0x11, 0x70]);
        wanted.extend(long.as_bytes());
        wanted.extend([LAST | CLOSE, 2, 3, 232]);
        assert!(heard == wanted, "{:?}", &heard[..20]);
    }

    #[tokio::test]
    async fn one_that_is_not_listened_to_is_seen_to_leave() {
        let (mut socket, mut client) = socket().await;
        client
            .write_all(&frame(LAST | TEXT, b"later"))
            .await
            .unwrap();
        let mut left = Box::pin(socket.left());
        assert!(timeout(Duration::from_millis(50), &mut left).await.is_err());
        drop(client);
        timeout(Duration::from_secs(1), left).await.unwrap();
        assert_eq!(socket.piece().await.unwrap().bytes, "later");
    }
}
