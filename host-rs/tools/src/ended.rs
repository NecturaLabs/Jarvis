//! How a call ended, for its line in the log.

use std::time::Instant;

use jarvis_program::log::{Event, Level, Outcome};
use serde_json::Value;
use tokio::task::JoinError;

/// A call, for its one line in the log: which tool, how it ended, and never what it was asked.
pub struct Told {
    request: String,
    tool: String,
    began: Instant,
}

impl Told {
    pub fn new(request: &str, tool: &str) -> Self {
        Self {
            request: request.to_owned(),
            tool: tool.to_owned(),
            began: Instant::now(),
        }
    }

    pub fn ended(&self, result: &Result<Value, JoinError>) {
        let end = End::of(result);
        let mut line = Event::new(end.level, "tools.call.ended", "The tool program did a call")
            .request(&self.request)
            .code("tool", &self.tool)
            .outcome(end.outcome)
            .took(self.began.elapsed());
        if !end.error.is_empty() {
            line = line.error(end.error);
        }
        if let Some(status) = end.status {
            line = line.count("status", status);
        }
        if let Some(found) = end.found {
            line = line.count("found", found);
        }
        line.write();
    }
}

/// What the log says of how a call ended: codes and numbers, and none of the answer's words.
pub struct End {
    pub level: Level,
    pub outcome: Outcome,
    pub error: String,
    /// The status a site or Spotify answered with.
    pub status: Option<u64>,
    /// How much a search or the archive found.
    pub found: Option<u64>,
}

impl End {
    pub fn of(result: &Result<Value, JoinError>) -> Self {
        let (level, outcome, error) = match result {
            // Python answers it: this program lacks the tool or its data, or cannot read the call.
            Ok(Value::Null) => (Level::Info, Outcome::Refused, "left-to-python"),
            Ok(result) => match failure(result) {
                Some("stopped") => (Level::Info, Outcome::Stopped, ""),
                Some(error) => (Level::Info, Outcome::Failed, error),
                None => (Level::Info, Outcome::Ok, ""),
            },
            Err(error) if error.is_cancelled() => (Level::Info, Outcome::Stopped, ""),
            Err(_) => (Level::Error, Outcome::Failed, "panicked"),
        };
        let result = result.as_ref().unwrap_or(&Value::Null);
        let found = &result["found"];
        let found = [found, &found["hits"], &found["pictures"]];
        Self {
            level,
            outcome,
            error: error.to_owned(),
            status: [&result["status"], &result["failed"]["status"]]
                .into_iter()
                .find_map(Value::as_u64),
            found: found
                .into_iter()
                .find_map(Value::as_array)
                .map(|found| found.len() as u64),
        }
    }
}

/// The kind of failure an answer tells of, "" when it names none, or `None` when it tells of none.
/// The web's answers, Spotify's `answer` and what a command has `done` have `ok`; what was not done is
/// under `failed`. A command that was stopped with its request is only `stopped`.
fn failure(result: &Value) -> Option<&str> {
    if result.as_object().is_some_and(serde_json::Map::is_empty) {
        return Some("inside"); // something on this computer, which Python words
    }
    if let Some(failed) = result.get("failed") {
        return Some(failed["kind"].as_str().unwrap_or_default());
    }
    if result["stopped"] == true {
        return Some("stopped");
    }
    if result.get("artists").is_some_and(Value::is_null) {
        return Some("no-library"); // no part of it came
    }
    let answers = [result, &result["answer"], &result["done"]];
    if answers.iter().any(|answer| answer["ok"] == false) {
        return Some(if result["busy"].is_number() {
            "busy"
        } else {
            ""
        });
    }
    None
}
