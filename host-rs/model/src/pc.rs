//! The model server as the requests of this PC ask it: `jarvisctl -p`, and later the
//! voice. What `strata_model` of `jarvis_host/app.py` makes, and what `StrataModel` of
//! `jarvis/model.py` does for a request.
//!
//! There is one of these for each mode, with the settings as that mode has them. A call keeps what it
//! began with, whatever the user switches to meanwhile.
//!
//! All of it waits, so it is called on a thread of the request and never inside of a runtime.

use std::{
    collections::HashMap,
    io,
    path::Path,
    sync::{Arc, Mutex, PoisonError, atomic::AtomicBool},
    time::{Duration, Instant},
};

use bytes::Bytes;
use http::Method;
use jarvis_services::{
    Place, Role, Strata, efforts, memory, read_run_config, systemd::Systemd, units::STRATA,
};
use jarvis_tools_web::{service::json as read_json, wire::Later};
use serde_json::{Map, Value};
use tokio::{runtime, select, sync::watch, task::spawn_blocking, time::timeout};

use crate::{
    client::{Client, Known, Piece, Question, Served},
    fault::{Fault, Kind},
    openers,
    server::{Model, Told, Trouble},
};

/// The authorities this PC trusts, for a server on another computer without a certificate of the
/// user's own.
const PUBLIC: &str = "/etc/ssl/certs/ca-certificates.crt";
/// How long a server on another computer may take to be reached, and to say what it serves then.
const REACHED: Duration = Duration::from_secs(2);
const SAYS: Duration = Duration::from_secs(1);
/// How long what it said holds, so that one that is down costs a request one wait.
const HOLDS: Duration = Duration::from_secs(5);
/// How long the one here may take to say what it serves.
const LISTS: Duration = Duration::from_secs(5);
/// Longer than any call: each has a time of its own for all of it.
const LONGEST_CALL: f64 = 86_400.0;
/// More than any list of models.
const LONGEST_LIST: usize = 1 << 20;
const STATES: [&str; 4] = ["loaded", "unloaded", "loading", "failed"];
const NAME: usize = 160;
/// The least and the most of `strata.context`.
const CONTEXT: std::ops::RangeInclusive<u64> = 2_048..=262_144;

/// Writes an event of the audit log.
pub type Audit = Arc<dyn Fn(&str, Map<String, Value>) + Send + Sync>;

/// Stops the call it is given to, from any thread.
#[derive(Clone, Debug, Default)]
pub struct Stop(watch::Sender<bool>);

impl Stop {
    pub fn now(&self) {
        self.0.send_replace(true);
    }

    async fn comes(&self) {
        // An error would say that `self` is gone.
        let _ = self.0.subscribe().wait_for(|is_now| *is_now).await;
    }
}

/// What a server says that it serves. `None` for what it does not say.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Seen {
    pub is_there: bool,
    pub state: Option<String>,
    pub name: Option<String>,
    pub context: Option<u64>,
    pub pictures: Option<bool>,
}

pub struct Server {
    client: Client,
    host: Arc<Host>,
}

struct Host {
    model: Arc<Model>,
    /// The file of the model that is served here, if that is known.
    file: Option<String>,
    strata: Strata,
    place: Place,
    audit: Audit,
    seen: Mutex<Option<(Instant, Seen)>>,
}

impl Server {
    /// The server that `values`, the settings as a mode has them, and `strata` of the same mode name.
    ///
    /// # Errors
    ///
    /// Its address cannot be used.
    pub fn of(
        values: &Map<String, Value>,
        strata: Strata,
        key: String,
        place: &Place,
        audit: Audit,
    ) -> Result<Self, String> {
        let asked = &values["model"];
        let number = |name: &str| asked[name].as_f64();
        let patience_s = number("request_timeout_s").ok_or("model.request_timeout_s is missing")?;
        let is_remote = strata.mode == Role::Remote;
        let connect_s = match is_remote {
            true => patience_s.min(REACHED.as_secs_f64()),
            false => patience_s,
        };
        let told = told(address(asked, &strata), key, &strata, connect_s);
        let model = Model::try_from(told).map_err(|error| error.to_string())?;
        let model = Arc::new(model);
        // Without a run config that can be used no server starts here. `jarvisctl doctor` says why.
        let run = read_run_config(&strata).ok();
        let tokenizer = run.as_ref().and_then(|run| run.tokenizer());
        let own = if is_remote {
            None
        } else {
            efforts::of(&strata)
        };
        let served = Served {
            name: asked["model"].as_str().unwrap_or_default().to_owned(),
            temperature: number("temperature"),
            thinking_temperature: number("thinking_temperature"),
            logit_bias: tokenizer
                .map(|folder| openers::bias(Path::new(folder)))
                .unwrap_or_default(),
            efforts: own.map_or_else(HashMap::new, |own| {
                let own = own.sent().map(str::to_owned);
                ["low", "medium", "high"]
                    .map(str::to_owned)
                    .into_iter()
                    .zip(own)
                    .collect()
            }),
            patience_s,
            is_remote,
        };
        let host = Arc::new(Host {
            model: Arc::clone(&model),
            file: run.and_then(|run| run.model()),
            strata,
            place: place.clone(),
            audit,
            seen: Mutex::default(),
        });
        Ok(Self {
            client: Client::knowing(model, served, Box::new(Arc::clone(&host))),
            host,
        })
    }

    /// The same, asked for the model that it said it serves.
    pub fn named(self, name: String) -> Self {
        Self {
            client: self.client.named(name),
            ..self
        }
    }

    pub fn is_remote(&self) -> bool {
        self.host.is_remote()
    }

    /// What it serves. It loads and writes nothing for this.
    pub fn seen(&self) -> Seen {
        let seen = within(&Stop::default(), self.host.seen());
        seen.ok().flatten().unwrap_or_default()
    }

    /// Whether the model is in memory. `None` when nobody can tell, as while the server starts.
    pub fn is_loaded(&self) -> Option<bool> {
        let state = within(&Stop::default(), self.host.state());
        state.ok()??.map(|state| state == "loaded")
    }

    /// The message the model answers with, as `Client::ask` gives it. `hear` gets each piece on this
    /// thread. The beginning of the prompt stays in the server's memory for the next request.
    ///
    /// # Errors
    ///
    /// There is no answer, or `stop` came first.
    pub fn ask(
        &self,
        question: Question,
        hear: &mut (dyn FnMut(Piece<'_>) + Send),
        stop: &Stop,
    ) -> Result<Value, Fault> {
        let question = question.pinned();
        let said = within(stop, async {
            // The server would load it all the same, and the kernel take a program's memory for it.
            if question.loads()
                && let Some(why) = self.host.no_room().await
            {
                return Err(why);
            }
            self.client.answer(&question, hear).await
        });
        match said {
            Ok(said) => said.unwrap_or_else(|| Err(Fault::stopped())),
            Err(error) => {
                let why = error.kind().to_string();
                Err(Fault::of(Kind::Lost, "unreached", &[("why", &why)]))
            }
        }
    }
}

/// Does `work` until `stop` comes, which gives nothing. What it leaves is not waited for.
fn within<T>(stop: &Stop, work: impl Future<Output = T>) -> io::Result<Option<T>> {
    let runtime = runtime::Builder::new_current_thread()
        .enable_all()
        .build()?;
    let done = runtime.block_on(async {
        select! {
            biased;
            () = stop.comes() => None,
            done = work => Some(done),
        }
    });
    runtime.shutdown_background();
    Ok(done)
}

/// How the server at `address` is reached, with the certificates that it is known by.
pub fn told(address: String, key: String, strata: &Strata, connect_s: f64) -> Told {
    let is_remote = strata.mode == Role::Remote;
    let own = Some(&strata.tls_ca).filter(|own| is_remote && !matches!(own.as_str(), "" | "."));
    Told {
        address,
        key,
        patience_s: LONGEST_CALL,
        connect_s,
        is_remote,
        certificates: own.map_or(PUBLIC, String::as_str).into(),
    }
}

/// Where the server is asked. `Config.model_base_url`.
pub fn address(asked: &Value, strata: &Strata) -> String {
    match asked["base_url"].as_str() {
        Some(set) if !set.is_empty() => set.to_owned(),
        _ if strata.mode == Role::Remote => strata.far_address(),
        _ => {
            let listen = &strata.listen;
            let host = match listen.contains(':') {
                true => format!("[{listen}]"),
                false => listen.clone(),
            };
            format!("http://{host}:{}/v1", strata.port)
        }
    }
}

/// The state of a listed model. A server that lists none has its engine down: none is in memory.
pub fn state(listed: &Value) -> Option<String> {
    let listed = listed["data"].as_array()?;
    if listed.is_empty() {
        return Some("unloaded".to_owned());
    }
    let model = listed.iter().find(|model| model.is_object())?;
    match &model["status"]["value"] {
        Value::Null => None,
        Value::String(state) => Some(state.clone()),
        other => Some(other.to_string()),
    }
}

/// What the list of its models says.
pub fn seen(listed: &Value) -> Seen {
    let models = listed["data"].as_array().map(Vec::as_slice);
    let model = models.and_then(|models| models.iter().find(|model| model.is_object()));
    let known = model.unwrap_or(&Value::Null);
    let is_name = |name: &&str| {
        let is_plain = |byte: u8| byte.is_ascii_alphanumeric() || b"_./:@-".contains(&byte);
        (1..=NAME).contains(&name.len()) && name.bytes().all(is_plain)
    };
    Seen {
        is_there: model.is_some() || models.is_some_and(<[Value]>::is_empty),
        state: state(listed).filter(|state| STATES.contains(&state.as_str())),
        name: known["id"].as_str().filter(is_name).map(str::to_owned),
        context: known["context_length"]
            .as_u64()
            .filter(|size| CONTEXT.contains(size)),
        pictures: known["vision"].as_bool(),
    }
}

impl Host {
    fn is_remote(&self) -> bool {
        self.model.is_remote()
    }

    /// The models it lists. `None` when it cannot be asked or does not say.
    async fn listed(&self) -> Option<Value> {
        let within = match self.is_remote() {
            true => REACHED + SAYS,
            false => LISTS,
        };
        let begins = AtomicBool::new(false);
        let asked = async {
            let asked = self
                .model
                .ask(Method::GET, "/models", Bytes::new(), &begins);
            let mut reply = asked.await.ok()?;
            let is_answer = (200..300).contains(&reply.status);
            let (said, is_all) = reply.up_to(LONGEST_LIST).await.ok()?;
            (is_answer && is_all).then(|| read_json(&said)).flatten()
        };
        timeout(within, asked).await.ok().flatten()
    }

    async fn seen(&self) -> Seen {
        if let Some(seen) = self.just_seen() {
            return seen;
        }
        let listed = self.listed().await;
        let seen = listed.as_ref().map(seen).unwrap_or_default();
        if self.is_remote() {
            let mut kept = self.seen.lock().unwrap_or_else(PoisonError::into_inner);
            *kept = Some((Instant::now(), seen.clone()));
        }
        seen
    }

    /// What one on another computer said a moment ago.
    fn just_seen(&self) -> Option<Seen> {
        let kept = self.seen.lock().unwrap_or_else(PoisonError::into_inner);
        let (when, seen) = kept.as_ref()?;
        (when.elapsed() < HOLDS).then(|| seen.clone())
    }

    async fn state(&self) -> Option<String> {
        if self.is_remote() {
            return self.seen().await.state;
        }
        state(&self.listed().await?)
    }

    /// Why the model must not load now. What is in memory, or on its way there, needs no more room.
    async fn no_room(&self) -> Option<Fault> {
        if self.is_remote() {
            return None;
        }
        let (file, strata, place) = (self.file.clone(), self.strata.clone(), self.place.clone());
        let held = spawn_blocking(move || {
            memory::of_model(file, strata.resident_experts, &strata, &place)
        });
        let held = held.await.ok().filter(memory::Verdict::short)?;
        if let Some("loaded" | "loading") = self.state().await.as_deref() {
            return None;
        }
        (self.audit)("ram_refused", held.event("model load"));
        Some(Fault::saying(Kind::NoRoom, held.why()))
    }
}

impl Known for Arc<Host> {
    fn gone<'a>(&'a self, _: &'a Trouble) -> Later<'a, Option<Fault>> {
        Box::pin(async move {
            // systemd starts no server without the file, nor one whose own check of the memory failed.
            if let Some(file) = self.file.clone() {
                let path = file.clone();
                let is_there = spawn_blocking(move || Path::new(&path).is_file()).await;
                if !is_there.unwrap_or(true) {
                    return Some(Fault::of(Kind::Missing, "missing", &[("file", &file)]));
                }
            }
            if let Some(why) = self.no_room().await {
                return Some(why);
            }
            let place = self.place.clone();
            let is_off = spawn_blocking(move || Systemd { place: &place }.turned_off(STRATA)).await;
            let is_off = is_off.unwrap_or_default();
            is_off.then(|| Fault::of(Kind::Off, "off", &[]))
        })
    }

    fn may_answer(&self) -> bool {
        self.just_seen().is_none_or(|seen| seen.is_there)
    }
}

#[cfg(test)]
mod tests;
