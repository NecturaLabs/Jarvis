//! HTTP/1.1, over TLS or not: one request a connection, as the Python server also has it.

use std::{io, sync::Arc, time::Duration};

use bytes::BytesMut;
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    sync::Semaphore,
    time::timeout,
};

use crate::{
    door::{Door, Look, Reply},
    told::{self, Told, Via},
};

/// How long a client may stay silent before its request is whole.
const SILENCE: Duration = Duration::from_secs(10);
/// How long a client may take nothing of its reply.
pub const STALL: Duration = Duration::from_secs(60);
const PIECE: usize = 64 * 1024;

/// Serves plain HTTP until the task ends, `most` connections at once and no more.
pub async fn accept(listener: TcpListener, most: usize, door: Arc<Door>) {
    let slots = Arc::new(Semaphore::new(most));
    loop {
        let client = next(&listener).await;
        let Ok(slot) = Arc::clone(&slots).try_acquire_owned() else {
            told::full(Via::Http1);
            continue; // the connection closes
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
        match listener.accept().await {
            Ok((client, _)) => {
                // Each piece of a reply leaves at once.
                let _ = client.set_nodelay(true);
                return client;
            }
            Err(error) => told::no_connection(&error),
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
    let mut told = Told::new(Via::Http1);
    let ended = if let Some(wanted) = wanted
        && let Some(reply) = door.answer(&wanted).await
    {
        write_reply(&mut client, &reply).await
    } else {
        pass_on(client, &read, door, &mut told).await
    };
    if ended.is_ok() {
        told.ok();
    }
    ended
}

async fn write_reply(client: &mut (impl AsyncWrite + Unpin), reply: &Reply) -> io::Result<()> {
    let mut head = String::from("HTTP/1.1 200 OK\r\n");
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
async fn pass_on<S>(client: S, read: &[u8], door: &Door, told: &mut Told) -> io::Result<()>
where
    S: AsyncRead + AsyncWrite + Unpin,
{
    let (mut from_server, mut to_server) = door.hand_on(told).await?.into_split();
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
