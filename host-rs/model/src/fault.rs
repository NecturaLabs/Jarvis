//! Why the model server gave no answer, in the words that the user hears and that the audit log
//! keeps. Python's `jarvis/model.py` takes them from `contracts/model_server.json` as well.

use jarvis_contracts::Json;
use jarvis_program::words::fill;

use crate::client::Failed;

pub(crate) const CONTRACT: &str = include_str!("../../../contracts/model_server.json");
/// What the user is told. What of it fits a question that is too long depends on the request.
pub const SAID: Json = Json::new(CONTRACT).at("said");
const FAILED: Json = Json::new(CONTRACT).at("failed");

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    /// The request or this question was stopped.
    Stopped,
    /// The question does not fit into the model's window. The server may say how many tokens it has.
    TooLong(Option<u64>),
    /// The server here is down, and the file of its model is not there.
    Missing,
    /// The server here is down, and there is too little free memory for its model.
    NoRoom,
    /// The server here was turned off.
    Off,
    /// The server is down and does not come back by itself.
    Gone,
    /// The server will not take this request, however often it is asked.
    Refused,
    /// There is no answer this time.
    Lost,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Fault {
    pub kind: Kind,
    /// The server is on another computer, and it was not reached or refused.
    pub is_remote: bool,
    /// For the audit log. It can hold words of the server, but never the key.
    pub text: String,
}

impl Fault {
    /// One that the audit log keeps in the words `name` of the contract, about these things.
    pub(crate) fn of(kind: Kind, name: &str, about: &[(&str, &str)]) -> Self {
        Self::saying(kind, fill(FAILED.at(name).words(), about))
    }

    pub(crate) fn saying(kind: Kind, text: String) -> Self {
        Self {
            kind,
            is_remote: false,
            text,
        }
    }

    pub(crate) fn stopped() -> Self {
        Self::saying(Kind::Stopped, String::new())
    }

    pub(crate) fn of_remote(self) -> Self {
        Self {
            is_remote: true,
            ..self
        }
    }

    /// What the user is told. `None` for a request that was stopped or is too long: what to say of
    /// those depends on what the request did.
    pub fn said(&self) -> Option<&'static str> {
        let name = match self.kind {
            Kind::Stopped | Kind::TooLong(_) => return None,
            Kind::Missing => "missing",
            Kind::NoRoom => "no_room",
            Kind::Off => "off",
            Kind::Gone | Kind::Refused | Kind::Lost if self.is_remote => "remote",
            Kind::Gone | Kind::Refused | Kind::Lost => "down",
        };
        Some(SAID.at(name).words())
    }

    /// The same for the engine.
    pub fn failed(&self) -> Failed {
        match self.kind {
            Kind::Stopped => Failed::Stopped,
            Kind::TooLong(_) => Failed::TooLong,
            Kind::Lost => Failed::Lost,
            Kind::Missing | Kind::NoRoom | Kind::Off | Kind::Gone | Kind::Refused => {
                Failed::Lasting
            }
        }
    }
}
