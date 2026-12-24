//! The model server of the settings, as the requests of this program ask it. `jarvis_host/modelclient.py` has the
//! client that loads and frees its model.

use std::{
    cell::RefCell,
    path::PathBuf,
    sync::{
        Arc, Mutex, PoisonError,
        atomic::{AtomicBool, Ordering},
    },
    thread::{self, Thread},
    time::Duration,
};

use jarvis_local::auditlog::Rules;
use jarvis_model::{
    client::{self, Part, Question},
    fault::Fault,
    pc::{self, Server},
};
use jarvis_services::{Mode, Place, Role, Strata, said};
use jarvis_system::scope::Stop;
use serde_json::{Map, Value};

use crate::{
    audit::{Audit, rules},
    model::{Model, Patience, Piece},
    setup::{Setup, key},
};

thread_local! {
    /// The request whose question this thread asks, for what the server's client notes of it.
    static ASKING: RefCell<String> = const { RefCell::new(String::new()) };
}

/// One client for each mode. A call goes on with its own when the user changes the mode.
pub struct Servers {
    key: String,
    place: Place,
    rules: Rules,
    kept: Mutex<Vec<(Mode, Arc<Server>)>>,
}

impl Servers {
    /// Of these settings, as they were read. What a server on another computer says of its model goes
    /// over them. An error says what is wrong, and what helps.
    pub fn of(settings: &mut Map<String, Value>, place: &Place) -> Result<Self, String> {
        let strata = Strata::read(settings, Mode::Normal);
        let strata = strata.ok_or("the settings of [strata] cannot be used")?;
        if strata.mode == Role::Backend {
            return Err(said("serves_only"));
        }
        let servers = Self {
            key: key(&strata, place)?,
            place: place.clone(),
            rules: rules(&settings["privacy"]),
            kept: Mutex::default(),
        };
        if strata.mode == Role::Remote {
            let seen = servers.made(settings, strata)?.seen();
            let mut over = |section: &str, name: &str, value: Option<Value>| {
                if let Some(value) = value {
                    settings[section][name] = value;
                }
            };
            over("strata", "context", seen.context.map(Value::from));
            over("strata", "remote_pictures", seen.pictures.map(Value::from));
            let name = seen.name.filter(|name| !name.is_empty());
            over("model", "model", name.map(Value::from));
        }
        Ok(servers)
    }

    fn made(&self, values: &Map<String, Value>, strata: Strata) -> Result<Server, String> {
        let (state, rules) = (PathBuf::from(&self.place.state), self.rules);
        let audit = move |event: &str, fields: Map<String, Value>| {
            let audit = Audit {
                state: state.clone(),
                rules,
                tags: Map::new(),
                request: ASKING.with_borrow(Clone::clone),
                hears: None,
            };
            audit.record(event, fields.into());
        };
        Server::of(
            values,
            strata,
            self.key.clone(),
            &self.place,
            Arc::new(audit),
        )
    }

    /// Who answers the questions of a request in a mode.
    pub fn asks(&self, setup: &Setup, request: &str) -> Result<Box<dyn Model + Send>, String> {
        let mut kept = self.kept.lock().unwrap_or_else(PoisonError::into_inner);
        let known = kept.iter().find(|(mode, _)| *mode == setup.mode);
        let server = if let Some((_, server)) = known {
            server.clone()
        } else {
            let server = Arc::new(self.made(&setup.values, setup.strata.clone())?);
            kept.push((setup.mode, server.clone()));
            server
        };
        Ok(Box::new(Asks {
            server,
            request: request.into(),
        }))
    }
}

/// The server, asked by one request.
struct Asks {
    server: Arc<Server>,
    request: String,
}

/// How often a stop is looked for while the server answers.
const LOOK: Duration = Duration::from_millis(5);

impl Model for Asks {
    fn is_loaded(&self) -> Option<bool> {
        self.server.is_loaded()
    }

    fn ask(
        &self,
        body: &Value,
        patience: Patience,
        stop: &Stop,
        hear: Option<&mut (dyn FnMut(Piece<'_>) + Send)>,
    ) -> Result<Value, Fault> {
        ASKING.set(self.request.clone());
        let mut question = Question::of_engine(body.clone(), patience.answer);
        if !patience.load.is_zero() {
            question = question.loading(patience.load);
        }
        let mut nobody = |_: Piece<'_>| {};
        let hear = match hear {
            Some(hear) => hear,
            None => {
                question = question.unheard();
                &mut nobody
            }
        };
        let mut tell = |piece: client::Piece<'_>| {
            hear(match piece.part {
                Part::Thought => Piece::Thought(piece.chars),
                Part::Words(words) => Piece::Words(words),
                Part::Call {
                    index,
                    name,
                    arguments,
                } => Piece::Call {
                    at: usize::try_from(index).unwrap_or(usize::MAX),
                    name,
                    arguments,
                },
            });
        };
        let (ends, is_over) = (pc::Stop::default(), AtomicBool::new(false));
        thread::scope(|scope| {
            let looks = scope.spawn(|| {
                while !is_over.load(Ordering::Acquire) {
                    if stop.is_set() {
                        return ends.now();
                    }
                    thread::park_timeout(LOOK);
                }
            });
            let _over = Over(&is_over, looks.thread());
            self.server.ask(question, &mut tell, &ends)
        })
    }
}

/// Ends the look for a stop at once with the answer, a panic of the hearer included.
struct Over<'a>(&'a AtomicBool, &'a Thread);

impl Drop for Over<'_> {
    fn drop(&mut self) {
        self.0.store(true, Ordering::Release);
        self.1.unpark();
    }
}
