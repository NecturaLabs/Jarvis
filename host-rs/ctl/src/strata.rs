//! What the model server says of itself. Asking never loads the model.

use std::{net::SocketAddr, os::unix::fs::MetadataExt as _, path::Path, time::Duration};

use http::{Request, header};
use http_body_util::{BodyExt as _, Empty, Limited};
use hyper::{body::Bytes, client::conn::http1};
use hyper_util::rt::TokioIo;
use jarvis_services::{Place, Strata, read_run_config};
use jarvis_system::file;
use serde_json::{Map, Value};
use tokio::{net::TcpStream, runtime, time::timeout};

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
    /// It is not there, or it refused.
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
            base: base
                .chars()
                .all(plain)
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
            Said::Answer(measured) => Some(measured),
            Said::Nothing => Some(Value::Null),
        }
    }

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
        let answer = async {
            let stream = TcpStream::connect(self.address).await.ok()?;
            let (mut sender, connection) = http1::handshake(TokioIo::new(stream)).await.ok()?;
            tokio::spawn(connection);
            let answer = sender.send_request(request).await.ok()?;
            let body = answer.status().is_success().then(|| answer.into_body())?;
            Limited::new(body, LONGEST).collect().await.ok()
        };
        let runtime = runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .ok()?;
        match runtime.block_on(async { timeout(wait, answer).await }) {
            Ok(Some(body)) => Some(Said::Answer(serde_json::from_slice(&body.to_bytes()).ok()?)),
            Ok(None) | Err(_) => Some(Said::Nothing),
        }
    }
}

/// The key in the server's environment file, and none without the file. `None` for a file that
/// others can read, or that holds more than plain text: Python says so.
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
    Some(text.lines().find_map(value).unwrap_or_default())
}
