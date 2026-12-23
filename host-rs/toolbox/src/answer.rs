//! What the smaller calls are asked and answer.

use jarvis_tools_media::Failed;
use jarvis_tools_spotify::Step;
use serde::Deserialize;
use serde_json::{Value, json};

/// An empty one lets Python find out for itself, and say in its own way, what fails on this computer.
pub fn media_answer(answer: Result<Value, Failed>) -> Value {
    answer.unwrap_or_else(|failed| match failed {
        Failed::Said(text) => json!({"failed": {"kind": "operation", "text": text}}),
        Failed::Stopped(text) => json!({"failed": {"kind": "stopped", "text": text}}),
        Failed::Inside(_) => json!({}),
    })
}

/// A sum, which the calculator of the terminal client works out.
#[derive(Deserialize)]
pub struct Calculated {
    expression: String,
}

impl Calculated {
    pub fn answer(&self) -> Value {
        match jarvis_local::work_out(&self.expression) {
            Ok(answer) => json!({"answer": answer}),
            Err(no) => json!({"why": no.why, "unreadable": no.unreadable}),
        }
    }
}

/// What is about to leave for the web, the user's newest words, and the filters that are off.
#[derive(Deserialize)]
pub struct Judged {
    pub requests: Vec<Leaving>,
    pub user: String,
    pub off: Vec<String>,
    /// The filter that refused them at the first look.
    pub again: Option<String>,
}

#[derive(Deserialize)]
pub struct Leaving {
    about_to: String,
    sends: String,
}

impl Leaving {
    pub fn told(&self) -> jarvis_filter::Request<'_> {
        jarvis_filter::Request {
            about_to: &self.about_to,
            sends: &self.sends,
        }
    }
}

/// What the model answered to a `filter_question`, asked with the same filters off.
#[derive(Deserialize)]
pub struct Answered {
    pub message: Value,
    pub off: Vec<String>,
}

/// The arguments of a call that has two steps.
#[derive(Deserialize)]
pub struct Operation {
    pub step: Step,
    pub args: serde_json::Map<String, Value>,
}
