//! `jarvis-web`: the front door of Jarvis Web.
//!
//! The Python server starts this program with a private socket as its standard input, and over it
//! gives it the address to serve and what to know (`link`). A request this program does not answer
//! itself goes back to the Python server on a socket of its own.

mod api;
mod door;
mod files;
mod head;
mod link;
mod plain;
mod pyjson;
mod quic;
mod store;
mod streams;
mod tls;
mod words;

use std::{process::ExitCode, sync::Arc, time::Duration};

use anyhow::Context as _;
use tokio::signal::unix::{SignalKind, signal};

use crate::{door::Door, link::Link};

/// How long the replies under way get to reach their readers once the Python server is gone.
const LAST_REPLIES: Duration = Duration::from_secs(2);
const THREADS: usize = 4;

fn main() -> ExitCode {
    let mut arguments = std::env::args().skip(1);
    if let Some(first) = arguments.next() {
        if first == "--version" && arguments.next().is_none() {
            println!(
                "jarvis-web {} protocol {}",
                env!("CARGO_PKG_VERSION"),
                link::PROTOCOL
            );
            return ExitCode::SUCCESS;
        }
        eprintln!("jarvis-web takes no arguments but --version: `jarvisctl webchat` starts it");
        return ExitCode::from(2);
    }
    // What a panic says may hold part of a request, which never goes to the log.
    std::panic::set_hook(Box::new(|panic| match panic.location() {
        Some(place) => eprintln!("jarvis-web: a request failed at {place}"),
        None => eprintln!("jarvis-web: a request failed"),
    }));
    let served = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(THREADS)
        .enable_all()
        .build()
        .context("could not start")
        .and_then(|runtime| runtime.block_on(serve()));
    match served {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("jarvis-web: {error:#}");
            ExitCode::FAILURE
        }
    }
}

async fn serve() -> anyhow::Result<()> {
    // A stop reaches this program and the Python server at once. The Python server first sets its
    // running requests aside and tells their pages, through here: the end is its socket closing.
    let _held = [
        signal(SignalKind::terminate())?,
        signal(SignalKind::interrupt())?,
        signal(SignalKind::hangup())?,
    ];
    let (link, hello, mut sockets) = Link::open(std::io::stdin()).await?;
    let link = Arc::new(link);
    anyhow::ensure!(!sockets.is_empty(), "no address to serve");
    let listener = std::net::TcpListener::from(sockets.remove(0));
    listener.set_nonblocking(true)?;
    let listener = tokio::net::TcpListener::from_std(listener)?;
    let tls = hello.tls.as_ref().map(tls::Tls::load).transpose()?;
    let connections = hello.connections;
    let door = Arc::new(Door::new(hello, Arc::clone(&link))?);
    let quic = match (&tls, sockets.pop()) {
        (Some(tls), Some(socket)) => Some(tls.quic(socket.into())?),
        _ => None,
    };
    link.ready().await?;
    let tcp = match tls {
        Some(tls) => tokio::spawn(tls::accept(listener, tls, Arc::clone(&door))),
        None => tokio::spawn(plain::accept(listener, connections, Arc::clone(&door))),
    };
    let udp = quic.map(|endpoint| tokio::spawn(tls::accept_quic(endpoint, Arc::clone(&door))));
    link.listen().await;
    tcp.abort();
    if let Some(udp) = udp {
        udp.abort();
    }
    door.finish(LAST_REPLIES).await;
    Ok(())
}
