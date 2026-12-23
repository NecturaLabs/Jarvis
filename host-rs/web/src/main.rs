//! `jarvis-web`: the front door of Jarvis Web.
//!
//! The Python server starts this program with a private socket as its standard input, and over it
//! gives it the address to serve and what to know (`link`). A request this program does not answer
//! itself goes back to the Python server on a socket of its own.

mod api;
mod door;
#[cfg_attr(
    not(test),
    expect(
        dead_code,
        reason = "until a request runs here, only the look-ups call it"
    )
)]
mod engine;
mod files;
mod hardware;
mod head;
mod link;
mod pages;
mod pictures;
mod plain;
mod query;
mod quic;
mod reader;
mod release;
mod runs;
mod shown;
mod socket;
mod store;
mod streams;
mod tls;
mod told;
mod words;
mod workspace;

use std::{process::ExitCode, sync::Arc, time::Duration};

use anyhow::Context as _;
use tokio::signal::unix::{SignalKind, signal};

use crate::{door::Door, link::Link};

/// How long the replies under way get to reach their readers once the Python server is gone.
const LAST_REPLIES: Duration = Duration::from_secs(2);
const THREADS: usize = 4;

fn main() -> ExitCode {
    let (version, sources) = (env!("CARGO_PKG_VERSION"), env!("JARVIS_SOURCES"));
    if let Some(done) = jarvis_program::begin("jarvis-web", version, link::PROTOCOL, sources) {
        return done;
    }
    let served = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(THREADS)
        .enable_all()
        .build()
        .context("could not start")
        .and_then(|runtime| runtime.block_on(serve()));
    match served {
        Ok(()) => ExitCode::SUCCESS,
        // Only a sentence of this program's own is logged: what caused it may name a file.
        Err(error) => {
            let why = error.downcast_ref::<&'static str>();
            jarvis_program::failed(why.copied().unwrap_or("something unexpected"))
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
    let log_level = hello.log_level.clone();
    let door = Arc::new(Door::new(hello, Arc::clone(&link))?);
    let quic = match (&tls, sockets.pop()) {
        (Some(tls), Some(socket)) => Some(tls.quic(socket.into())?),
        _ => None,
    };
    let requests = door.requests_of_accounts();
    let mut cut = None;
    if let Some(life) = &requests {
        // Before anyone may send: what waits longest goes on first.
        cut = Some((Arc::clone(life), life.reserve().await));
    }
    link.ready().await?;
    jarvis_program::ready(env!("CARGO_PKG_VERSION"), &log_level);
    let tcp = match tls {
        Some(tls) => tokio::spawn(tls::accept(listener, tls, Arc::clone(&door))),
        None => tokio::spawn(plain::accept(listener, connections, Arc::clone(&door))),
    };
    let udp = quic.map(|endpoint| tokio::spawn(tls::accept_quic(endpoint, Arc::clone(&door))));
    if let Some((life, cut)) = cut {
        tokio::spawn(life.resume(cut));
    }
    link.listen(|asked| {
        if let Some(life) = &requests {
            tokio::spawn(Arc::clone(life).tell(asked));
        }
    })
    .await;
    tcp.abort();
    if let Some(udp) = udp {
        udp.abort();
    }
    door.finish(LAST_REPLIES).await;
    told::rest(true);
    Ok(())
}
