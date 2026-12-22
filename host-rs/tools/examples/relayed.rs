//! `jarvis-tools` for tests, with a network that ends at a local server. It is never installed.
//!
//! Python's tests start it as they start the program itself, through a script that names the
//! server's port and a folder with this PC's networks. Names, connections and certificates are the
//! server's to answer; every check is the program's own.

use std::{
    io,
    net::{IpAddr, SocketAddr},
    sync::Arc,
};

use jarvis_tools_web::wire::{Later, Opened, Secure, Wire};
use tokio::{
    io::{AsyncBufReadExt as _, AsyncWriteExt as _, BufReader},
    net::TcpStream,
};

struct Relay(u16);

impl Relay {
    async fn ask(&self, line: String) -> io::Result<(BufReader<TcpStream>, String)> {
        let mut stream = BufReader::new(TcpStream::connect(("127.0.0.1", self.0)).await?);
        stream.write_all(format!("{line}\n").as_bytes()).await?;
        let mut answer = String::new();
        stream.read_line(&mut answer).await?;
        Ok((stream, answer.trim_end().to_owned()))
    }
}

impl Wire for Relay {
    fn resolve<'a>(&'a self, host: &'a str, port: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        Box::pin(async move {
            let (_, found) = self.ask(format!("resolve {port} {host}")).await?;
            let found: Vec<IpAddr> = found.split(' ').filter_map(|ip| ip.parse().ok()).collect();
            Ok(found)
        })
    }

    fn open<'a>(
        &'a self,
        address: SocketAddr,
        secure: Option<Secure<'a>>,
    ) -> Later<'a, io::Result<Opened>> {
        Box::pin(async move {
            let (name, offered) = match &secure {
                Some(to) => (to.name, if to.http2 { "h2" } else { "http/1.1" }),
                None => ("-", "-"),
            };
            let (ip, port) = (address.ip(), address.port());
            let line = format!("open {ip} {port} {name} {offered}");
            match self.ask(line).await? {
                (stream, ok) if ok == "ok" => Ok(Opened {
                    stream: Box::new(stream),
                    http2: false,
                }),
                _ => Err(io::ErrorKind::ConnectionRefused.into()),
            }
        })
    }
}

fn main() -> anyhow::Result<()> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let [port, networks] = &args[..] else {
        anyhow::bail!("a port and a folder");
    };
    let relay = Relay(port.parse()?);
    jarvis_tools::serve(networks, |_| Ok(Arc::new(relay)))
}
