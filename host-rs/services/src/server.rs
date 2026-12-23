//! The model server as Jarvis asks it: for its state, to load its model and to free it. Nothing here has
//! it generate a token, and only [`Server::load`] loads the model.

use std::{
    io,
    net::SocketAddr,
    path::Path,
    pin::{Pin, pin},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    task::{Context, Poll, ready},
    time::{Duration, Instant},
};

use http::{Request, header};
use http_body_util::{BodyExt as _, Full, Limited};
use hyper::{body::Bytes, client::conn::http1};
use hyper_util::rt::TokioIo;
use serde_json::{Map, Value};
use tokio::{
    io::{AsyncRead, AsyncWrite, ReadBuf},
    net::TcpStream,
    runtime,
    time::timeout,
};

use crate::{Place, Strata, files, read_run_config};

/// How long it has to list its model, and to tell its measurements.
const LISTED: Duration = Duration::from_secs(5);
const MEASURED: Duration = Duration::from_secs(2);
/// How long it has to free the model.
const FREED: Duration = Duration::from_secs(30);
/// How long it has to load the model, which waits for a graphics card three times 15 minutes at most.
const LOADED: Duration = Duration::from_secs(3 * 900 + 120);
/// How often it is looked whether anybody still waits.
const LOOK: Duration = Duration::from_millis(50);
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

/// What came of a request.
enum Came {
    Answer(Bytes),
    /// Nothing, or a refusal.
    Nothing,
    /// The begin of an answer, or it could not be asked at all.
    Broken,
    /// It has the request and had not answered when nobody waited any more.
    Late,
}

impl Server {
    /// `None` for one that only Python asks: at a name instead of an address, over TLS, with a key
    /// that is not as Jarvis writes it.
    pub fn of(settings: &Map<String, Value>, strata: &Strata, place: &Place) -> Option<Self> {
        let set = settings["model"]["base_url"].as_str()?;
        let (address, base) = match set.strip_prefix("http://") {
            Some(set) => {
                let (address, base) = set.split_at(set.find('/')?);
                let address = match address.strip_prefix("localhost") {
                    Some(port) => format!("127.0.0.1{port}"),
                    None => address.to_owned(),
                };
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

    /// Why there is no state of the model.
    pub const fn gone(&self) -> &'static str {
        if self.missing {
            "missing"
        } else {
            "unreachable"
        }
    }

    /// The model's state, as in `loaded`, and none when the server tells none. `None` for Python to
    /// say.
    pub fn state(&self) -> Option<Option<String>> {
        let Said::Answer(listed) = self.get(&format!("{}/models", self.base), LISTED)? else {
            return Some(None);
        };
        let listed = listed.get("data").and_then(Value::as_array);
        // It lists no model while its engine is down: the model is not in memory.
        if listed.is_some_and(Vec::is_empty) {
            return Some(Some("unloaded".into()));
        }
        let model = listed.and_then(|models| models.iter().find(|model| model.is_object()));
        let state = model.and_then(|model| model.get("status")?.get("value"));
        match state {
            None | Some(Value::Null) => Some(None),
            Some(Value::String(state)) => {
                Some(Some(state.clone()).filter(|state| !state.is_empty()))
            }
            Some(_) => None,
        }
    }

    /// The model's state once more, for one who only needs to know whether it answers with one.
    pub fn now(&self) -> Option<String> {
        self.state().flatten()
    }

    /// Its measurements, and none when it tells none. `None` for Python to ask.
    pub fn measured(&self) -> Option<Value> {
        match self.get("/metrics", MEASURED)? {
            Said::Answer(measured) => Some(measured),
            Said::Nothing => Some(Value::Null),
        }
    }

    /// Asks it to free the model, once, and whether it did. An answer that breaks off is none.
    pub fn unload(&self) -> bool {
        matches!(self.post("unload", FREED, &|| false), Came::Answer(_))
    }

    /// Asks it to load the model, once, waits until it has, and returns whether it took that on. The
    /// load goes on there when `enough` says that nobody waits any more.
    pub fn load(&self, enough: &dyn Fn() -> bool) -> bool {
        matches!(
            self.post("load", LOADED, enough),
            Came::Answer(_) | Came::Late
        )
    }

    fn post(&self, what: &str, wait: Duration, enough: &dyn Fn() -> bool) -> Came {
        let request = Request::post(format!("{}/{what}", self.base))
            .header(header::CONTENT_TYPE, "application/json")
            .body(Bytes::from_static(b"{}").into());
        request.map_or(Came::Broken, |request| self.send(request, wait, enough))
    }

    /// What it answers. `None` for Python, when something came that is no plain answer in time.
    fn get(&self, path: &str, wait: Duration) -> Option<Said> {
        let request = Request::get(path).body(Full::default()).ok()?;
        match self.send(request, wait, &|| false) {
            Came::Answer(body) => Some(Said::Answer(serde_json::from_slice(&body).ok()?)),
            Came::Nothing | Came::Late => Some(Said::Nothing),
            Came::Broken => None,
        }
    }

    /// Sends a request with the key. The wait is for all of the answer, and ends with `enough` once it
    /// is sent.
    fn send(
        &self,
        mut request: Request<Full<Bytes>>,
        wait: Duration,
        enough: &dyn Fn() -> bool,
    ) -> Came {
        // Python's client sends no request without a key. The server would refuse it.
        if self.key.is_empty() {
            return Came::Nothing;
        }
        for (name, value) in [
            (header::HOST, self.address.to_string()),
            (header::ACCEPT, "application/json".into()),
            (header::AUTHORIZATION, format!("Bearer {}", self.key)),
        ] {
            let Ok(value) = value.try_into() else {
                return Came::Broken;
            };
            request.headers_mut().insert(name, value);
        }
        let spoke = Arc::new(AtomicBool::new(false));
        let sent = Arc::new(AtomicBool::new(false));
        let answer = async {
            let stream = TcpStream::connect(self.address).await.ok()?;
            let stream = Heard {
                stream,
                spoke: spoke.clone(),
                wrote: false,
                sent: sent.clone(),
            };
            let (mut sender, connection) = http1::handshake(TokioIo::new(stream)).await.ok()?;
            tokio::spawn(connection);
            let answer = sender.send_request(request).await.ok()?;
            if !answer.status().is_success() {
                return Some(Came::Nothing);
            }
            let body = Limited::new(answer.into_body(), LONGEST).collect().await;
            Some(Came::Answer(body.ok()?.to_bytes()))
        };
        let runtime = runtime::Builder::new_current_thread().enable_all().build();
        let Ok(runtime) = runtime else {
            return Came::Broken;
        };
        let began = Instant::now();
        let until = began + wait;
        let came = runtime.block_on(async {
            let mut answer = pin!(answer);
            loop {
                let left = until.saturating_duration_since(Instant::now());
                // What is not sent is not asked for, however little time there is.
                let may_end = sent.load(Ordering::Relaxed) || began.elapsed() > LISTED;
                if left.is_zero() || (may_end && enough()) {
                    return None;
                }
                if let Ok(came) = timeout(left.min(LOOK), &mut answer).await {
                    return Some(came);
                }
            }
        });
        match came {
            Some(Some(came)) => came,
            _ if spoke.load(Ordering::Relaxed) => Came::Broken,
            None if sent.load(Ordering::Relaxed) => Came::Late,
            _ => Came::Nothing,
        }
    }
}

/// A connection that notes whether anything came, and whether what it had to say went out.
struct Heard {
    stream: TcpStream,
    spoke: Arc<AtomicBool>,
    wrote: bool,
    sent: Arc<AtomicBool>,
}

impl AsyncRead for Heard {
    fn poll_read(
        mut self: Pin<&mut Self>,
        context: &mut Context<'_>,
        into: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let before = into.filled().len();
        let read = ready!(Pin::new(&mut self.stream).poll_read(context, into));
        if into.filled().len() > before {
            self.spoke.store(true, Ordering::Relaxed);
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
        let wrote = ready!(Pin::new(&mut self.stream).poll_write(context, bytes));
        self.wrote |= wrote.is_ok();
        Poll::Ready(wrote)
    }

    fn poll_flush(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<io::Result<()>> {
        let flushed = ready!(Pin::new(&mut self.stream).poll_flush(context));
        if self.wrote && flushed.is_ok() {
            self.sent.store(true, Ordering::Relaxed);
        }
        Poll::Ready(flushed)
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_shutdown(context)
    }
}

/// The key in the server's environment file, and none without the file. `None` for a file that
/// others can read, or that holds more than plain text, and for a key that no request can carry:
/// Python says so.
fn key(path: &Path) -> Option<String> {
    let Some(text) = files::read_private(path.to_str()?).ok()? else {
        return Some(String::new());
    };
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

    /// A server that says this once it is asked, and then waits.
    fn server(says: &'static [u8]) -> Server {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        thread::spawn(move || {
            let (mut asks, _) = listener.accept().unwrap();
            let _ = asks.read(&mut [0; 1024]);
            asks.write_all(says).unwrap();
            // Until the other side has given up.
            let _ = asks.read(&mut [0; 1024]);
        });
        Server {
            address,
            base: String::new(),
            key: "a-key".into(),
            missing: false,
        }
    }

    fn asked(says: &'static [u8]) -> Option<Said> {
        server(says).get("/", Duration::from_millis(200))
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

    #[test]
    fn a_load_goes_on_when_nobody_waits_for_it_any_more() {
        let took = |says| server(says).load(&|| false);
        assert!(took(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"));
        assert!(!took(
            b"HTTP/1.1 409 Conflict\r\nContent-Length: 2\r\n\r\n{}"
        ));

        let began = Instant::now();
        assert!(server(b"").load(&|| began.elapsed() > Duration::from_millis(200)));
        assert!(began.elapsed() < Duration::from_secs(20));
        // It is asked for also when nobody waited from the start.
        assert!(server(b"").load(&|| true));
        // One that is not there takes nothing on.
        let mut gone = server(b"");
        gone.address = SocketAddr::from(([127, 0, 0, 1], 1));
        assert!(!gone.load(&|| false));
        assert!(!gone.load(&|| true));
    }
}
