//! `jarvis-tools` for tests, with a network that ends at a local server. It is never installed.
//!
//! Python's tests start it as they start the program itself, through a script that names the
//! server's port and a folder with this PC's networks. Names, connections and certificates are the
//! server's to answer; every check is the program's own.

use std::{
    io,
    net::{IpAddr, SocketAddr},
    os::fd::AsRawFd,
    path::Path,
    process::ExitCode,
    sync::Arc,
    time::Duration,
};

use jarvis_system::scope::{self, Job, Ran, Runner, Stop, Systemd, Trouble};
use jarvis_tools::Place;
use jarvis_tools_processes::{
    Pc, Space,
    drives::{Drive, Unknown},
};
use jarvis_tools_spotify::world::{Computer, World};
use jarvis_tools_web::wire::{Later, Opened, Secure, Wire};
use serde_json::{Value, json};
use tokio::{
    io::{AsyncBufReadExt as _, AsyncWriteExt as _, BufReader},
    net::TcpStream,
};

/// Where the server listens. With a clock, time and chance are the server's to answer as well.
#[derive(Clone, Copy)]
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

impl Relay {
    /// A clock that does not answer has the program fail inside, which the test then sees.
    #[expect(clippy::expect_used, reason = "this is a test's own program")]
    async fn told(&self, line: String) -> String {
        self.ask(line).await.expect("the test's clock").1
    }

    #[expect(clippy::expect_used, reason = "this is a test's own program")]
    async fn seconds(&self, line: &str) -> f64 {
        let said = self.told(line.to_owned()).await;
        said.parse().expect("a number of seconds")
    }
}

impl World for Relay {
    fn now(&self) -> Later<'_, f64> {
        Box::pin(self.seconds("now"))
    }

    fn wall(&self) -> Later<'_, f64> {
        Box::pin(self.seconds("wall"))
    }

    fn sleep(&self, seconds: f64) -> Later<'_, ()> {
        Box::pin(async move { drop(self.told(format!("sleep {seconds}")).await) })
    }

    fn sample(&self, below: usize, count: usize) -> Later<'_, Vec<usize>> {
        Box::pin(async move {
            let drawn = self.told(format!("sample {below} {count}")).await;
            drawn.split(' ').filter_map(|at| at.parse().ok()).collect()
        })
    }
}

impl Pc for Relay {
    fn pause(&self, time: Duration) {
        self.waits(&format!("pause {}", time.as_secs_f64()));
    }

    fn space(&self, folder: &Path) -> Option<Space> {
        let said = self.waits(&format!("space {}", folder.display()));
        let (total, used) = said.trim_end().split_once(' ')?;
        Some(Space {
            total: total.parse().ok()?,
            used: used.parse().ok()?,
        })
    }

    /// A test never meets the drives of the PC.
    fn drives(&self, _: Duration) -> Result<Vec<Drive>, Unknown> {
        Err(Unknown::NoAnswer)
    }
}

impl Relay {
    /// Asks from a thread that may wait.
    #[expect(clippy::expect_used, reason = "this is a test's own program")]
    fn waits(&self, line: &str) -> String {
        use std::io::{BufRead as _, Write as _};

        let mut stream = std::net::TcpStream::connect(("127.0.0.1", self.0)).expect("the test");
        writeln!(stream, "{line}").expect("the test's PC");
        let mut answer = String::new();
        let read = std::io::BufReader::new(stream).read_line(&mut answer);
        read.expect("the test's PC");
        answer
    }
}

impl Runner for Relay {
    /// The test stands in for a program that runs, as far as it has one: it is given the command line,
    /// the file on standard input by its place in `/proc`, and the numbers of the other open ones.
    fn run(&self, job: Job, stop: Stop) -> scope::Later<'_, Result<Ran, Trouble>> {
        Box::pin(async move {
            let input = job
                .input
                .as_ref()
                .map(|file| format!("/proc/{}/fd/{}", std::process::id(), file.as_raw_fd()));
            let asked = json!({
                "command": job.command.iter().map(|word| word.to_string_lossy()).collect::<Vec<_>>(),
                "unit": job.unit,
                "limit": job.limit.as_secs_f64(),
                "keep": job.keep,
                "input": input,
                "given": job.given.iter().map(AsRawFd::as_raw_fd).collect::<Vec<_>>(),
            });
            let said = self.told(format!("run {asked}")).await;
            let said: Value = serde_json::from_str(&said).unwrap_or_default();
            if said["real"] == true {
                return Systemd.run(job, stop).await;
            }
            if said["missing"] == true {
                return Err(Trouble::NotStarted(io::ErrorKind::NotFound));
            }
            if said["stopped"] == true {
                return Err(Trouble::Stopped { ended: true });
            }
            Ok(Ran {
                status: said["status"]
                    .as_i64()
                    .and_then(|status| i32::try_from(status).ok()),
                output: said["output"].as_str().unwrap_or_default().to_owned(),
                ended: said["ended"] != false,
            })
        })
    }

    fn sleep(&self, time: Duration) -> scope::Later<'_, ()> {
        Box::pin(async move { drop(self.told(format!("sleep {}", time.as_secs_f64())).await) })
    }
}

fn main() -> anyhow::Result<ExitCode> {
    if let Some(done) = jarvis_tools::helped() {
        return Ok(done);
    }
    let args: Vec<String> = std::env::args().skip(1).collect();
    let [port, networks, clock] = &args[..] else {
        anyhow::bail!("a port, a folder and whose clock");
    };
    let relay = Relay(port.parse()?);
    let (world, pc): (Arc<dyn World>, Arc<dyn Pc>) = if clock == "test" {
        (Arc::new(relay), Arc::new(relay))
    } else {
        (
            Arc::new(Computer::default()),
            Arc::new(jarvis_tools_processes::Computer),
        )
    };
    let place = Place {
        networks: networks.into(),
        world,
        runner: Arc::new(relay),
        pc,
        program: "/proc/self/exe".into(),
        log: None,
    };
    jarvis_tools::serve(place, |_| Ok(Arc::new(relay)))?;
    Ok(ExitCode::SUCCESS)
}
