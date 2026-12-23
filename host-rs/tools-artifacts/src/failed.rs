//! Why a call did nothing, in words for the model, which Python says as well.

use std::io;

use jarvis_contracts::{Json, TEXTS};
use jarvis_reports::Wrong;
use serde::Serialize;

pub const SAID: Json = TEXTS.at("artifact_tools");

#[derive(Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    Operation,
    /// The model has to see something first. Then the same call may come again.
    Incomplete,
    NotBuilt,
}

#[derive(Debug, Serialize)]
pub struct Failed {
    pub kind: Kind,
    pub text: String,
}

impl Failed {
    pub fn new(text: String) -> Self {
        Self {
            kind: Kind::Operation,
            text,
        }
    }

    pub fn unseen(what: &str) -> Self {
        Self {
            kind: Kind::Incomplete,
            text: say(what, &[]),
        }
    }
}

impl From<Wrong> for Failed {
    fn from(wrong: Wrong) -> Self {
        if wrong.is_not_built() {
            let text = TEXTS.at("artifacts").at("not_built").words().to_owned();
            return Self {
                kind: Kind::NotBuilt,
                text,
            };
        }
        Self::new(wrong.0)
    }
}

impl From<io::Error> for Failed {
    fn from(error: io::Error) -> Self {
        let why = error.to_string();
        let why = why.split(" (os error").next().unwrap_or_default();
        Self::new(say("disk", &[("why", why)]))
    }
}

impl From<rustix::io::Errno> for Failed {
    fn from(error: rustix::io::Errno) -> Self {
        io::Error::from(error).into()
    }
}

/// The words of `contracts/texts.json` by their name, with what stands in them.
pub fn say(name: &str, fills: &[(&str, &str)]) -> String {
    let mut said = SAID.at(name).words().to_owned();
    for (field, value) in fills {
        said = said.replace(&format!("{{{field}}}"), value);
    }
    said
}
