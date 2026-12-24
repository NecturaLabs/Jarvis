//! The model server as the commands ask it, here or on another computer of the user's: for its state,
//! its measurements, and to free its model. Nothing here loads the model or has it say anything.

use std::{
    path::Path,
    sync::atomic::AtomicBool,
    time::{Duration, Instant},
};

use http::Method;
use jarvis_model::{
    pc::{Seen, address, seen, told},
    server::{Model, Told, Trouble},
};
use jarvis_services::{Mode, Place, Role, Strata, keys, model_name, read_run_config};
use jarvis_tools_web::service::json;
use serde_json::{Map, Value};
use tokio::{runtime, time::timeout};

use crate::line::{LINE, filled};

/// How long the server here has to list its model, to tell its measurements, and to free the model.
const LISTED: Duration = Duration::from_secs(5);
const MEASURED: Duration = Duration::from_secs(2);
const FREED: Duration = Duration::from_secs(30);
/// How long any server may take to be reached, and one that is only looked at to say what it serves.
const REACHED: Duration = Duration::from_secs(2);
const SAYS: Duration = Duration::from_secs(1);
/// More than any answer.
const LONGEST: usize = 8 << 20;

/// The model server that the settings name.
pub struct Server {
    told: Told,
    role: Role,
    /// What the settings call the model.
    name: String,
    key: Key,
    /// Whether the file of its model is known and not there.
    missing: bool,
}

/// Whether there is a key to ask it with.
#[derive(PartialEq)]
enum Key {
    There,
    Missing,
    Unreadable,
}

/// Why a server gave no answer that can be used, as `LINE.server` has it, with the status if there
/// is one.
struct Issue(&'static str, u16);

/// What a look at a server gave.
pub struct Looked {
    /// What it says of itself, or why it says nothing.
    found: Result<Seen, String>,
    name: String,
    milliseconds: u128,
    role: Role,
}

impl Server {
    /// The server for `strata`, which is of these settings.
    pub fn of(values: &Map<String, Value>, strata: &Strata, place: &Place) -> Self {
        let (key, state) = match keys::read(strata, place) {
            Ok(None) => (String::new(), Key::Missing),
            // One that no request can carry is none that Jarvis wrote.
            Ok(Some(key)) if key.bytes().all(|byte| byte.is_ascii_graphic()) => (key, Key::There),
            Ok(Some(_)) => (String::new(), Key::Unreadable),
            Err(_) => (String::new(), Key::Unreadable),
        };
        let run = match strata.mode {
            Role::Remote => None,
            Role::Local | Role::Backend => read_run_config(strata).ok(),
        };
        let file = run.and_then(|run| run.model());
        Self {
            told: told(
                address(&values["model"], strata),
                key,
                strata,
                REACHED.as_secs_f64(),
            ),
            role: strata.mode,
            name: match strata.mode {
                Role::Remote => strata.far_model.clone(),
                Role::Local | Role::Backend => model_name(strata),
            },
            key: state,
            missing: file.is_some_and(|file| !Path::new(&file).is_file()),
        }
    }

    /// The server as it is in the normal mode.
    pub fn usual(values: &Map<String, Value>, place: &Place) -> Self {
        Self::of(values, &Strata::of(values, Mode::Normal), place)
    }

    /// Why there is no state of the model.
    pub const fn gone(&self) -> &'static str {
        if self.missing {
            "missing"
        } else {
            "unreachable"
        }
    }

    /// The model's state, as in `loaded`. `None` when the server cannot be asked or tells none.
    pub fn state(&self) -> Option<String> {
        let listed = self.asked(Method::GET, "/models", LISTED).ok()?;
        jarvis_model::pc::state(&json(&listed)?).filter(|state| !state.is_empty())
    }

    /// Its measurements, and nothing when it tells none.
    pub fn measured(self) -> Value {
        // They are beside the API, not in it.
        let mut root = self;
        if let Some((way, rest)) = root.told.address.split_once("://") {
            let host = rest.split('/').next().unwrap_or_default();
            root.told.address = format!("{way}://{host}");
        }
        let measured = root.asked(Method::GET, "/metrics", MEASURED);
        measured
            .ok()
            .and_then(|measured| json(&measured))
            .unwrap_or_default()
    }

    /// Asks it to free the model, once, and whether it did.
    pub fn unload(&self) -> bool {
        self.asked(Method::POST, "/unload", FREED).is_ok()
    }

    /// Looks at the server, whichever computer it is on.
    pub fn look(&self) -> Looked {
        let began = Instant::now();
        let found = match self.asked(Method::GET, "/models", REACHED + SAYS) {
            Ok(listed) => {
                let seen = json(&listed).map(|listed: Value| seen(&listed));
                let seen = seen.filter(|seen| seen.is_there);
                seen.ok_or(Issue("invalid", 0))
            }
            Err(issue) => Err(issue),
        };
        let is_asked = self.key == Key::There;
        Looked {
            found: found.map_err(|Issue(name, status)| {
                filled(&LINE.server[name], &[("status", &status.to_string())])
            }),
            name: self.name.clone(),
            milliseconds: if is_asked {
                (began.elapsed() + Duration::from_micros(500)).as_millis()
            } else {
                0
            },
            role: self.role,
        }
    }

    /// The whole of its answer.
    fn asked(&self, method: Method, path: &str, wait: Duration) -> Result<Vec<u8>, Issue> {
        match self.key {
            Key::There => {}
            Key::Missing => return Err(Issue("no_key", 0)),
            Key::Unreadable => return Err(Issue("key_unread", 0)),
        }
        let gone = || Issue("gone", 0);
        let model = Model::try_from(self.told.clone()).map_err(|_| gone())?;
        let runtime = runtime::Builder::new_current_thread().enable_all().build();
        let runtime = runtime.map_err(|_| gone())?;
        let body = match method {
            Method::POST => "{}",
            _ => "",
        };
        let begins = AtomicBool::new(false);
        let answer = async {
            let mut reply = model.ask(method, path, body.into(), &begins).await?;
            let (said, is_whole) = reply.up_to(LONGEST).await?;
            Ok((reply.status, is_whole.then_some(said)))
        };
        let answer = runtime.block_on(async { timeout(wait, answer).await });
        runtime.shutdown_background(); // a name may still be looked up
        match answer.unwrap_or(Err(Trouble::Lost)) {
            Ok((200..300, Some(said))) => Ok(said),
            Ok((200..300, None)) => Err(Issue("invalid", 0)),
            Ok((status, _)) => Err(Issue("status", status)),
            Err(Trouble::Elsewhere) => Err(Issue("elsewhere", 0)),
            Err(Trouble::Untrusted) => Err(Issue("no_certificates", 0)),
            Err(Trouble::Unreached | Trouble::Lost) => Err(gone()),
        }
    }
}

impl Looked {
    pub fn is_there(&self) -> bool {
        self.found.is_ok()
    }

    /// Whether it is there and its model did not fail.
    pub fn is_well(&self) -> bool {
        let state = self.found.as_ref().map(|seen| seen.state.as_deref());
        state.is_ok_and(|state| state != Some("failed"))
    }

    /// The state of its model. `None` when it is not there.
    pub fn state(&self) -> Option<String> {
        let seen = self.found.as_ref().ok()?;
        Some(seen.state.clone().unwrap_or_else(|| "unknown".into()))
    }

    /// The size of the context it says it has.
    pub fn context(&self) -> Option<u64> {
        self.found.as_ref().ok()?.context
    }

    /// What it said, on one line.
    pub fn line(&self) -> String {
        let label = &LINE.server[match self.role {
            Role::Remote => "remote",
            Role::Local | Role::Backend => "backend",
        }];
        let mut fields = self.fields();
        if self.found.as_ref().is_ok_and(|seen| seen.state.is_none()) {
            fields.insert("model".into(), (*LINE.server["no_state"]).into());
        }
        shown(label, &fields)
    }

    /// The same as fields of an answer.
    pub fn fields(&self) -> Map<String, Value> {
        let (state, name, issue) = match &self.found {
            Ok(seen) => (
                seen.state.as_deref().unwrap_or("unknown"),
                seen.name.as_ref(),
                "",
            ),
            Err(issue) => ("unreachable", None, &**issue),
        };
        let milliseconds = u64::try_from(self.milliseconds).unwrap_or(u64::MAX);
        [
            ("model", state.into()),
            ("model_name", name.unwrap_or(&self.name).as_str().into()),
            ("model_latency_ms", milliseconds.into()),
            ("model_reachable", self.is_there().into()),
            ("model_issue", issue.into()),
        ]
        .map(|(name, value): (_, Value)| (name.to_owned(), value))
        .into_iter()
        .collect()
    }
}

/// What such fields say of the server that is called `label`.
pub fn shown(label: &str, fields: &Map<String, Value>) -> String {
    let field = |name: &str| {
        fields
            .get(name)
            .map_or_else(String::new, jarvis_services::text_of)
    };
    let is_there = fields.get("model_reachable") == Some(&true.into());
    let issue = Some(field("model_issue")).filter(|issue| !issue.is_empty());
    let about = [
        ("label", label),
        ("name", &*field("model_name")),
        ("state", &field("model")),
        ("ms", &field("model_latency_ms")),
        (
            "issue",
            &issue.unwrap_or_else(|| LINE.server["gone"].clone()),
        ),
    ];
    filled(
        &LINE.server[if is_there { "there" } else { "not_there" }],
        &about,
    )
}
