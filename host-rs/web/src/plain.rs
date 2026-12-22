//! HTTP/1.1, over TLS or not: one request a connection, as the Python server also has it.

use std::{io, sync::Arc, time::Duration};

use bytes::{Bytes, BytesMut};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    sync::Semaphore,
    time::{Instant, timeout},
};

use crate::door::{Answered, Door, Look, Reply};

/// How long a client may stay silent before its request is whole.
const SILENCE: Duration = Duration::from_secs(10);
/// How long the body of a request may take that this program answers, and pause.
pub const WHOLE_BODY: Duration = Duration::from_secs(10);
pub const BODY_PAUSE: Duration = Duration::from_secs(5);
/// How long a client may take nothing of its reply.
pub const STALL: Duration = Duration::from_secs(60);
const PIECE: usize = 64 * 1024;

/// Serves plain HTTP until the task ends, `most` connections at once and no more.
pub async fn accept(listener: TcpListener, most: usize, door: Arc<Door>) {
    let slots = Arc::new(Semaphore::new(most));
    loop {
        let client = next(&listener).await;
        let Ok(slot) = Arc::clone(&slots).try_acquire_owned() else {
            continue; // full: the connection closes
        };
        let door = Arc::clone(&door);
        tokio::spawn(async move {
            // A client that left is no error of ours.
            let _ = serve(client, &door).await;
            drop(slot);
        });
    }
}

/// The next connection. Without room for one (too many open files) it waits a moment.
pub async fn next(listener: &TcpListener) -> TcpStream {
    loop {
        if let Ok((client, _)) = listener.accept().await {
            // Each piece of a reply leaves at once.
            let _ = client.set_nodelay(true);
            return client;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

/// Answers the one request of a connection, or lets the Python server answer it.
pub async fn serve<S>(mut client: S, door: &Door) -> io::Result<()>
where
    S: AsyncRead + AsyncWrite + Unpin,
{
    let mut read = BytesMut::with_capacity(4096);
    let wanted = loop {
        match door.look(&read) {
            Look::Own(wanted) => break Some(wanted),
            Look::HandOn => break None,
            Look::More => {}
        }
        match timeout(SILENCE, client.read_buf(&mut read)).await {
            Ok(Ok(0)) if read.is_empty() => return Ok(()),
            Ok(Ok(0)) => break None,
            Ok(Ok(_)) => {}
            Ok(Err(error)) => return Err(error),
            Err(_) => return Ok(()),
        }
    };
    let _under_way = door.enter().await;
    if let Some(wanted) = wanted {
        let (head, length) = wanted.body().unwrap_or_default();
        let answered = match gather(&mut client, &mut read, head + length).await? {
            Gathered::Whole => {
                let body = Bytes::copy_from_slice(&read[head..head + length]);
                door.answer(&wanted, body).await
            }
            Gathered::Short => Answered::HandOn,
            Gathered::Slow => Answered::Reply(door.too_slow(&wanted)),
        };
        match answered {
            Answered::Reply(reply) => return write_reply(&mut client, &reply).await,
            Answered::Failed => return client.shutdown().await,
            Answered::HandOn => {}
        }
    }
    pass_on(client, &read, door).await
}

/// How the body of a request came.
pub enum Gathered {
    Whole,
    /// The client stopped sending before its end.
    Short,
    Slow,
}

/// Reads on until there are `whole` bytes.
async fn gather(
    client: &mut (impl AsyncRead + Unpin),
    read: &mut BytesMut,
    whole: usize,
) -> io::Result<Gathered> {
    let end = Instant::now() + WHOLE_BODY;
    while read.len() < whole {
        let left = end.saturating_duration_since(Instant::now());
        match timeout(left.min(BODY_PAUSE), client.read_buf(read)).await {
            Ok(Ok(0)) => return Ok(Gathered::Short),
            Ok(Ok(_)) => {}
            Ok(Err(error)) => return Err(error),
            Err(_) => return Ok(Gathered::Slow),
        }
    }
    Ok(Gathered::Whole)
}

async fn write_reply(client: &mut (impl AsyncWrite + Unpin), reply: &Reply) -> io::Result<()> {
    let reason = reply.status.canonical_reason().unwrap_or_default();
    let mut head = format!("HTTP/1.1 {} {reason}\r\n", reply.status.as_str());
    for (name, value) in &reply.headers {
        head.extend([name, ": ", value, "\r\n"]);
    }
    head.push_str("\r\n");
    write(client, head.as_bytes()).await?;
    write(client, &reply.body).await?;
    client.shutdown().await
}

/// Writes all of `bytes` to a client, as long as it goes on taking some.
async fn write(client: &mut (impl AsyncWrite + Unpin), mut bytes: &[u8]) -> io::Result<()> {
    while !bytes.is_empty() {
        let part = &bytes[..bytes.len().min(PIECE)];
        let taken = timeout(STALL, client.write(part)).await??;
        if taken == 0 {
            return Err(io::ErrorKind::WriteZero.into());
        }
        bytes = &bytes[taken..];
    }
    timeout(STALL, client.flush()).await?
}

/// Joins a client to the Python server, byte for byte, until the reply ends or the client is gone.
async fn pass_on<S>(client: S, read: &[u8], door: &Door) -> io::Result<()>
where
    S: AsyncRead + AsyncWrite + Unpin,
{
    let (mut from_server, mut to_server) = door.hand_on().await?.into_split();
    let (mut from_client, mut to_client) = tokio::io::split(client);
    let up = async {
        // The server may answer without reading everything: what follows is read and dropped.
        let mut heard = to_server.write_all(read).await.is_ok();
        let mut bytes = vec![0; PIECE / 4];
        loop {
            match from_client.read(&mut bytes).await {
                Ok(0) => break,
                Ok(count) => heard = heard && to_server.write_all(&bytes[..count]).await.is_ok(),
                Err(error) => return error,
            }
        }
        let _ = to_server.shutdown().await;
        std::future::pending().await // it only stopped sending: the reply goes on
    };
    let down = async {
        let mut bytes = vec![0; PIECE];
        while let Ok(count @ 1..) = from_server.read(&mut bytes).await {
            write(&mut to_client, &bytes[..count]).await?;
        }
        to_client.shutdown().await
    };
    tokio::select! {
        ended = down => ended,
        gone = up => Err(gone),
    }
}
