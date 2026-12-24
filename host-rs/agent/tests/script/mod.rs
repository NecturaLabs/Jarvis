//! A model that gives the answers of a script, and tools that do what a function says.
#![allow(dead_code, reason = "no test needs all of it")]

use std::{
    collections::VecDeque,
    sync::Mutex,
    thread,
    time::{Duration, Instant},
};

use jarvis_agent::{
    model::{Model, Patience, Piece},
    tool::{self, Done, Failed, Group},
};
use jarvis_gate::Args;
use jarvis_model::fault::{Fault, Kind};
use jarvis_system::scope::Stop;
use serde_json::{Value, json};

pub type Acts = Box<dyn Fn(&tool::Asked<'_>) -> Result<Done, Failed> + Send + Sync>;

/// What the script's `open_url` finds, which no log may hold.
pub const FOUND: &str = "https://a.example/?key=made-up";

/// Has every tool, each done by one function.
pub struct Script(pub Acts);

impl Group for Script {
    fn has(&self, _: &str) -> bool {
        true
    }

    fn prepare(&self, asked: &tool::Asked<'_>) -> Result<Args, Failed> {
        let mut args = asked.args.clone();
        if asked.tool.name == "open_url" {
            args.insert("url".into(), FOUND.into());
        }
        if asked.tool.name == "pc_volume" {
            args.insert("of".into(), "speakers".into()); // what the model never wrote
        }
        Ok(args)
    }

    fn withheld(&self, _: &str, args: &Args) -> Vec<String> {
        let is_kept = args.get("url").is_none_or(|url| url != FOUND);
        (!is_kept).then(|| "url".into()).into_iter().collect()
    }

    fn run(&self, asked: &tool::Asked<'_>) -> Result<Done, Failed> {
        (self.0)(asked)
    }
}

/// No answer, for this reason.
pub fn fault(kind: Kind) -> Fault {
    Fault {
        kind,
        is_remote: false,
        text: "made up".into(),
    }
}

pub type Answers = Box<dyn FnOnce(&Stop, Duration) -> Result<Value, Fault> + Send>;

/// Gives one answer after the other, and keeps what it was asked.
pub struct Scripted {
    pub answers: Mutex<VecDeque<Answers>>,
    pub asked: Mutex<Vec<Value>>,
    pub is_loaded: Option<bool>,
}

impl Model for Scripted {
    fn is_loaded(&self) -> Option<bool> {
        self.is_loaded
    }

    fn ask(
        &self,
        body: &Value,
        patience: Patience,
        stop: &Stop,
        hear: Option<&mut (dyn FnMut(Piece<'_>) + Send)>,
    ) -> Result<Value, Fault> {
        self.asked.lock().unwrap().push(body.clone());
        let next = self.answers.lock().unwrap().pop_front();
        let answer = next.expect("it was asked too often")(stop, patience.answer)?;
        if let Some(hear) = hear {
            for word in answer["content"]
                .as_str()
                .unwrap_or_default()
                .split_inclusive(' ')
            {
                hear(Piece::Words(word));
            }
            for (at, call) in answer["tool_calls"]
                .as_array()
                .into_iter()
                .flatten()
                .enumerate()
            {
                let function = &call["function"];
                hear(Piece::Call {
                    at,
                    name: function["name"].as_str().unwrap(),
                    arguments: function["arguments"].as_str().unwrap_or_default(),
                });
            }
        }
        Ok(answer)
    }
}

pub fn answer(message: Value, why: &str) -> Value {
    let mut whole = json!({
        "role": "assistant",
        "content": "",
        "finish_reason": why,
        "usage": {"prompt_tokens": 900, "completion_tokens": 9},
        "timings": {"cache_n": 7},
    });
    for (name, value) in message.as_object().unwrap() {
        whole[name] = value.clone();
    }
    whole
}

pub fn calls(calls: &[(&str, Value)]) -> Answers {
    let calls = calls.iter().enumerate().map(|(at, (name, args))| {
        let function = json!({"name": name, "arguments": args.to_string()});
        json!({"id": format!("call-{at}"), "type": "function", "function": function})
    });
    let calls: Vec<_> = calls.collect();
    Box::new(move |_, _| Ok(answer(json!({"tool_calls": calls}), "tool_calls")))
}

pub fn replies(words: &str) -> Answers {
    calls(&[("no_action", json!({"reply": words}))])
}

pub fn waits(stop: &Stop, within: Duration) -> Result<Value, Fault> {
    let until = Instant::now() + within;
    while !stop.is_set() {
        if Instant::now() > until {
            return Err(fault(Kind::Lost));
        }
        thread::sleep(Duration::from_millis(2));
    }
    Err(fault(Kind::Stopped))
}
