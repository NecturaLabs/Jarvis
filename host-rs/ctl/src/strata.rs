//! What the model server says of itself. Asking never loads the model.

use std::{
    io,
    net::SocketAddr,
    os::unix::fs::MetadataExt as _,
    path::Path,
    pin::Pin,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    task::{Context, Poll, ready},
    time::Duration,
};

use http::{Request, header};
use http_body_util::{BodyExt as _, Empty, Limited};
use hyper::{body::Bytes, client::conn::http1};
use hyper_util::rt::TokioIo;
use jarvis_services::{Place, Strata, read_run_config};
use jarvis_system::file;
use serde_json::{Map, Value};
use tokio::{
    io::{AsyncRead, AsyncWrite, ReadBuf},
    net::TcpStream,
    runtime,
    time::timeout,
};

use crate::performance;

/// How long it has to list its model, and to tell its measurements.
const LISTED: Duration = Duration::from_secs(5);
const MEASURED: Duration = Duration::from_secs(2);
/// More than any answer.
const LONGEST: usize = 8 << 20;

/// The model server of this computer.
pub struct Server {
    address: SocketAddr,
    /// The path of its API, as in `/v1`.
    base: String,
    key: String,
    /// Whether the file of its model is known and not there.
    missing: bool,
}

/// What came of asking.
enum Said {
    Answer(Value),
    /// It is not there, it refused, or it said nothing.
    Nothing,
}

impl Server {
    /// `None` for one that only Python asks: at a name instead of an address, over TLS, with a key
    /// that is not as Jarvis writes it.
    pub fn of(settings: &Map<String, Value>, strata: &Strata, place: &Place) -> Option<Self> {
        let set = settings["model"]["base_url"].as_str()?;
        let (address, base) = match set.strip_prefix("http://") {
            Some(set) => {
                let (address, base) = set.split_at(set.find('/')?);
                (address.parse().ok()?, base)
            }
            None if set.is_empty() => {
                let port = u16::try_from(strata.port).ok()?;
                (SocketAddr::new(strata.listen.parse().ok()?, port), "/v1")
            }
            None => return None,
        };
        let plain = |letter: char| letter.is_ascii_alphanumeric() || "/-_".contains(letter);
        let model = read_run_config(strata).ok().and_then(|run| run.model());
        Some(Self {
            address,
            base: (base.chars().all(plain) && !base.contains("//"))
                .then(|| base.trim_end_matches('/').to_owned())?,
            key: key(Path::new(&strata.key_file(place)))?,
            missing: model.is_some_and(|model| !Path::new(&model).is_file()),
        })
    }

    /// The model's state, as in `loaded`, or why there is none. `None` for Python to say.
    pub fn state(&self) -> Option<String> {
        let gone = if self.missing {
            "missing"
        } else {
            "unreachable"
        };
        let Said::Answer(listed) = self.get(&format!("{}/models", self.base), LISTED)? else {
            return Some(gone.into());
        };
        let listed = listed.get("data").and_then(Value::as_array);
        // It lists no model while its engine is down: the model is not in memory.
        if listed.is_some_and(Vec::is_empty) {
            return Some("unloaded".into());
        }
        let model = listed.and_then(|models| models.iter().find(|model| model.is_object()));
        let state = model.and_then(|model| model.get("status")?.get("value"));
        match state {
            None | Some(Value::Null) => Some(gone.into()),
            Some(Value::String(state)) if state.is_empty() => Some(gone.into()),
            Some(Value::String(state)) => Some(state.clone()),
            Some(_) => None,
        }
    }

    /// Its measurements, and none when it tells none. `None` for Python to ask.
    pub fn measured(&self) -> Option<Value> {
        match self.get("/metrics", MEASURED)? {
            Said::Answer(measured) => performance::is_plain(&measured).then_some(measured),
            Said::Nothing => Some(Value::Null),
        }
    }

    /// What it answers. `None` for Python, when something came that is no plain answer in time.
    fn get(&self, path: &str, wait: Duration) -> Option<Said> {
        // Python's client sends no request without a key. The server would refuse it.
        if self.key.is_empty() {
            return Some(Said::Nothing);
        }
        let request = Request::get(path)
            .header(header::HOST, self.address.to_string())
            .header(header::ACCEPT, "application/json")
            .header(header::AUTHORIZATION, format!("Bearer {}", self.key))
            .body(Empty::<Bytes>::new())
            .ok()?;
        let spoke = Arc::new(AtomicBool::new(false));
        let answer = async {
            let stream = TcpStream::connect(self.address).await.ok()?;
            let stream = Heard(stream, spoke.clone());
            let (mut sender, connection) = http1::handshake(TokioIo::new(stream)).await.ok()?;
            tokio::spawn(connection);
            let answer = sender.send_request(request).await.ok()?;
            if !answer.status().is_success() {
                return Some(None);
            }
            let body = Limited::new(answer.into_body(), LONGEST);
            body.collect().await.ok().map(Some)
        };
        let runtime = runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .ok()?;
        match runtime.block_on(async { timeout(wait, answer).await }) {
            Ok(Some(Some(body))) => {
                Some(Said::Answer(serde_json::from_slice(&body.to_bytes()).ok()?))
            }
            Ok(Some(None)) => Some(Said::Nothing),
            Ok(None) | Err(_) => (!spoke.load(Ordering::Relaxed)).then_some(Said::Nothing),
        }
    }
}

/// A connection that notes whether anything came.
struct Heard(TcpStream, Arc<AtomicBool>);

impl AsyncRead for Heard {
    fn poll_read(
        mut self: Pin<&mut Self>,
        context: &mut Context<'_>,
        into: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let before = into.filled().len();
        let read = ready!(Pin::new(&mut self.0).poll_read(context, into));
        if into.filled().len() > before {
            self.1.store(true, Ordering::Relaxed);
        }
        Poll::Ready(read)
    }
}

impl AsyncWrite for Heard {
    fn poll_write(
        mut self: Pin<&mut Self>,
        context: &mut Context<'_>,
        bytes: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.0).poll_write(context, bytes)
    }

    fn poll_flush(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.0).poll_flush(context)
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.0).poll_shutdown(context)
    }
}

/// The key in the server's environment file, and none without the file. `None` for a file that
/// others can read, or that holds more than plain text, and for a key that no request can carry:
/// Python says so.
fn key(path: &Path) -> Option<String> {
    if !path.is_symlink() && !path.try_exists().ok()? {
        return Some(String::new());
    }
    let opened = file::written(path)?;
    let found = opened.metadata().ok()?;
    if found.uid() != rustix::process::getuid().as_raw() || found.mode() & 0o077 != 0 {
        return None;
    }
    let text = std::io::read_to_string(opened).ok()?;
    if !text
        .bytes()
        .all(|byte| byte == b'\n' || (b' '..=b'~').contains(&byte))
    {
        return None;
    }
    let value = |line: &str| {
        let (name, value) = line.split_once('=')?;
        let value = value.trim();
        let inside = |quote| value.strip_prefix(quote)?.strip_suffix(quote);
        let value = inside('\'').or_else(|| inside('"')).unwrap_or(value);
        (name.trim() == "STRATA_API_KEY" && !value.is_empty()).then(|| value.to_owned())
    };
    let key = text.lines().find_map(value).unwrap_or_default();
    (!key.ends_with(' ')).then_some(key)
}

#[cfg(test)]
mod tests {
    use std::{
        io::{Read as _, Write as _},
        net::TcpListener,
        thread,
    };

    use super::*;

    /// What comes of asking a server that says this and then waits.
    fn asked(says: &'static [u8]) -> Option<Said> {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        thread::spawn(move || {
            let (mut asks, _) = listener.accept().unwrap();
            let _ = asks.read(&mut [0; 1024]);
            asks.write_all(says).unwrap();
            // Until the other side has given up.
            let _ = asks.read(&mut [0; 1024]);
        });
        let server = Server {
            address,
            base: String::new(),
            key: "a-key".into(),
            missing: false,
        };
        server.get("/", Duration::from_millis(200))
    }

    #[test]
    fn only_silence_counts_as_no_server() {
        assert!(matches!(asked(b""), Some(Said::Nothing)));
        for begun in [
            &b"H"[..],
            b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n{\"data\"",
        ] {
            assert!(asked(begun).is_none());
        }
    }
}
