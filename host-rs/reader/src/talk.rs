//! A talk over a socket, and the packets that hand one over.

use std::{
    io::{self, IoSlice},
    mem::MaybeUninit,
    os::fd::AsFd as _,
    os::unix::net::UnixStream as StdUnixStream,
    time::Duration,
};

use bytes::{Bytes, BytesMut};
use rustix::net::{SendAncillaryBuffer, SendAncillaryMessage, SendFlags, sendmsg};
use serde_json::{Value, json};
use tokio::{
    io::{AsyncReadExt as _, AsyncWriteExt as _, Interest},
    net::UnixStream,
    time::timeout,
};

const RELEASE: Duration = Duration::from_secs(1);
/// What is read of a talk at once.
const PIECE: usize = 64 * 1024;
/// `MAX_LINE` and `MAX_BYTES` in `speechproc/wire.py`: what one answer of a talk may have.
const LONGEST_LINE: usize = 128 * 1024;
const MOST_BYTES: usize = 1024 * 1024;
/// What [`Talk::whole`] takes: a page's words and its elements, or a picture.
const LARGEST: usize = 32 * 1024 * 1024;

/// A talk with the Python server about sound, or with `jarvis-reader`, in the format of the speech process: lines
/// of JSON, each with raw bytes (`speechproc/wire.py`). Dropped, it ends there too.
pub struct Talk {
    socket: UnixStream,
    read: BytesMut,
}

impl Talk {
    pub fn new(socket: StdUnixStream) -> io::Result<Self> {
        socket.set_nonblocking(true)?;
        Ok(Self {
            socket: UnixStream::from_std(socket)?,
            read: BytesMut::new(),
        })
    }

    /// Both ends of one.
    pub fn pair() -> io::Result<(Self, Self)> {
        let (one, other) = StdUnixStream::pair()?;
        Ok((Self::new(one)?, Self::new(other)?))
    }

    /// Sends all of `whole`, and that this is all.
    pub async fn give(&mut self, whole: &[u8]) -> anyhow::Result<()> {
        for piece in whole.chunks(PIECE) {
            self.say(json!({}), piece).await?;
        }
        self.say(json!({"end": true}), &[]).await
    }

    pub async fn say(&mut self, mut words: Value, sound: &[u8]) -> anyhow::Result<()> {
        if !sound.is_empty() {
            words["bytes"] = sound.len().into();
        }
        self.socket
            .write_all(format!("{words}\n").as_bytes())
            .await?;
        Ok(self.socket.write_all(sound).await?)
    }

    /// The next answer, for as long as it takes, with its bytes. Whoever stops waiting loses none of it.
    pub async fn answer(&mut self) -> anyhow::Result<(Value, Bytes)> {
        let mut seen = 0;
        let end = loop {
            if let Some(end) = self.read[seen..].iter().position(|byte| *byte == b'\n') {
                break seen + end + 1;
            }
            seen = self.read.len();
            anyhow::ensure!(seen < LONGEST_LINE, "a line that is too long");
            self.more().await?;
        };
        let words: Value = serde_json::from_slice(&self.read[..end])?;
        let size = words.get("bytes").and_then(Value::as_u64).unwrap_or(0);
        let size = usize::try_from(size)?;
        anyhow::ensure!(size <= MOST_BYTES, "more bytes than one answer has");
        while self.read.len() < end + size {
            self.more().await?;
        }
        let _ = self.read.split_to(end);
        Ok((words, self.read.split_to(size).freeze()))
    }

    /// Sends words that may be longer than a line, and raw bytes.
    pub async fn say_whole(&mut self, words: &Value, data: &[u8]) -> anyhow::Result<()> {
        let words = serde_json::to_vec(words)?;
        self.say(json!({"sizes": [words.len(), data.len()]}), &[])
            .await?;
        for piece in words.chunks(PIECE).chain(data.chunks(PIECE)) {
            self.say(json!({}), piece).await?;
        }
        Ok(())
    }

    /// What the other side sent with [`Self::say_whole`]. `asked` answers what it wants to know before.
    pub async fn whole(
        &mut self,
        asked: impl Fn(Value) -> Value,
    ) -> anyhow::Result<(Value, Vec<u8>)> {
        let sizes = loop {
            let (said, _) = self.answer().await?;
            match said.get("sizes") {
                Some(sizes) => break sizes.clone(),
                None => self.say(asked(said), &[]).await?,
            }
        };
        let (words, data): (usize, usize) = serde_json::from_value(sizes)?;
        let size = words.saturating_add(data);
        anyhow::ensure!(size <= LARGEST, "more than an answer has");
        let mut came = Vec::with_capacity(size);
        while came.len() < size {
            let (_, piece) = self.answer().await?;
            anyhow::ensure!(!piece.is_empty(), "an answer that is not whole");
            came.extend_from_slice(&piece);
        }
        anyhow::ensure!(came.len() == size, "an answer that is too long");
        let data = came.split_off(words);
        Ok((serde_json::from_slice(&came)?, data))
    }

    async fn more(&mut self) -> anyhow::Result<()> {
        self.read.reserve(PIECE);
        let read = self.socket.read_buf(&mut self.read).await?;
        anyhow::ensure!(read > 0, "the other side ended the talk");
        Ok(())
    }

    /// Ends it, and waits a moment until the Python server has let go of what was kept for it.
    pub async fn over(mut self) {
        if self.socket.shutdown().await.is_ok() {
            let _ = timeout(RELEASE, self.socket.read(&mut [0])).await;
        }
    }
}

/// Sends one packet, with a socket beside it.
pub async fn send(to: &UnixStream, words: &[u8], socket: Option<&StdUnixStream>) -> io::Result<()> {
    to.async_io(Interest::WRITABLE, || {
        let mut room = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(1))];
        let mut beside = SendAncillaryBuffer::new(&mut room);
        let sockets = socket.map(|socket| [socket.as_fd()]);
        if let Some(sockets) = &sockets {
            beside.push(SendAncillaryMessage::ScmRights(sockets));
        }
        let flags = SendFlags::DONTWAIT | SendFlags::NOSIGNAL;
        sendmsg(to, &[IoSlice::new(words)], &mut beside, flags)?;
        Ok(())
    })
    .await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn an_answer_has_an_end() {
        let bytes = |size: usize| format!("{{\"bytes\":{size}}}\n").into_bytes();
        let whole = [bytes(MOST_BYTES), vec![b'a'; MOST_BYTES]].concat();
        for (said, is_heard) in [
            (whole, true),
            (bytes(MOST_BYTES + 1), false),
            (vec![b' '; LONGEST_LINE + PIECE], false),
        ] {
            let (mut ours, mut theirs) = Talk::pair().unwrap();
            let says = tokio::spawn(async move {
                let _ = theirs.socket.write_all(&said).await;
                theirs // still open: only its size ends the wait
            });
            let heard = timeout(Duration::from_secs(5), ours.answer()).await;
            assert_eq!(heard.expect("it is no wait").is_ok(), is_heard);
            drop(ours);
            says.await.unwrap();
        }
    }

    #[tokio::test]
    async fn a_large_answer_comes_whole_after_what_it_asks() {
        let (mut ours, mut theirs) = Talk::pair().unwrap();
        let words = json!({"text": "ä".repeat(LONGEST_LINE)});
        let data = vec![7; 3 * MOST_BYTES];
        let (told, sent) = (words.clone(), data.clone());
        let says = tokio::spawn(async move {
            theirs
                .say(json!({"reaches": ["a", "b"]}), &[])
                .await
                .unwrap();
            let (why, _) = theirs.answer().await.unwrap();
            theirs.say_whole(&told, &sent).await.unwrap();
            why
        });
        let asked = |said: Value| json!({"why": said["reaches"]});
        assert_eq!(ours.whole(asked).await.unwrap(), (words, data));
        assert_eq!(says.await.unwrap(), json!({"why": ["a", "b"]}));
    }

    #[tokio::test]
    async fn an_answer_that_says_a_wrong_size_is_none() {
        for (sizes, piece) in [([LARGEST, 1], 0), ([1, 1], 3), ([1, 1], 0), ([2, 0], 2)] {
            let (mut ours, mut theirs) = Talk::pair().unwrap();
            theirs.say(json!({"sizes": sizes}), &[]).await.unwrap();
            theirs.say(json!({}), &vec![b'a'; piece]).await.unwrap();
            assert!(ours.whole(|_| Value::Null).await.is_err());
        }
    }
}
