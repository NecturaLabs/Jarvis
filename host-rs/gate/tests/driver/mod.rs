//! Plays one case of a web chat (`contracts/cases/gate_web.json`), for the tests and for the random
//! comparison with Python.

use std::collections::HashSet;

use jarvis_gate::{
    Heard, Request,
    web::{
        allow::{Work, is_something},
        check::{Check, Message, Now, Reply, Step, digest},
        instruction,
    },
};
use serde_json::{Value, json};

const ROOT: &str = "/home/user/chat";

fn text(value: &Value) -> String {
    value.as_str().unwrap_or_default().into()
}

/// Whether a file of a case is one, and no link.
fn is_file(case: &Value, path: &str) -> bool {
    let kind = case["files"][path].as_str();
    kind.is_some_and(|kind| kind != "folder" && !kind.starts_with("-> "))
}

fn work(case: &Value) -> Work {
    Work {
        root: ROOT.into(),
        task: serde_json::from_value(case.get("task").cloned().unwrap_or(json!({}))).unwrap(),
        prior_project: text(&case["left"]["project"]),
        prior_project_is_file: case["left"]["file"] == true,
        reviews: case["reviews"]
            .as_array()
            .is_some_and(|reviews| !reviews.is_empty()),
    }
}

/// The answer about an edit or a command.
pub fn change(case: &Value) -> Value {
    let mut work = work(case);
    work.bind_target(|path| is_file(case, path));
    let args = case["args"].as_object().unwrap();
    work.answer(&text(&case["scope"]), &text(&case["tool"]), args)
}

/// The request of a case, which grows while the model answers.
struct Chat {
    words: String,
    cancelled: bool,
    left_s: f64,
}

impl Chat {
    fn add(&mut self, words: &str) {
        self.words = [&*self.words, words].join("\n");
    }

    fn now(&self) -> Now<'_> {
        Now {
            words: &self.words,
            cancelled: self.cancelled,
            left_s: self.left_s,
            clock_s: 1.0,
        }
    }
}

fn history(case: &Value) -> Vec<Message> {
    let read = |message: &Value| Message {
        role: text(&message["role"]),
        content: text(&message["content"]),
        stopped: message["stopped"] == true,
        acted: is_something(&message["memory"]["actions"]),
    };
    case["history"]
        .as_array()
        .into_iter()
        .flatten()
        .map(read)
        .collect()
}

pub fn begun(case: &Value) -> Check {
    let left = |key: &str| case["left"][key].as_str().map(digest).unwrap_or_default();
    let (task, goal) = (left("words"), left("goal"));
    Check::new(work(case), &history(case), (&task, &goal), 600.0)
}

/// What the check makes of the words, each time, and what the model is asked.
pub fn check(case: &Value) -> Value {
    let mut check = begun(case);
    let mut chat = Chat {
        words: text(&case["words"]),
        cancelled: false,
        left_s: case["seconds"].as_f64().unwrap_or(600.0),
    };
    let mut answers = case["model"].as_array().unwrap().iter();
    let (mut asked, mut found) = (vec![], vec![]);
    let steps = case.get("then").cloned().unwrap_or(json!(["ask"]));
    for step in steps.as_array().unwrap() {
        if step == "stop" {
            chat.cancelled = true;
            continue;
        }
        if let Some(words) = step["added"].as_str() {
            chat.add(words);
            check.added();
            continue;
        }
        let is_file = |path: &str| is_file(case, path);
        let mut next = check.begin(&chat.now());
        let label = loop {
            next = match next {
                Step::Done(label) => break label,
                Step::TakeTurn => check.turn(&chat.now(), is_file),
                Step::Ask { question, .. } => {
                    let user = question["messages"][1]["content"].as_str().unwrap();
                    asked.push(serde_json::from_str::<Value>(user).unwrap());
                    let answer = answers.next().unwrap();
                    if let Some(words) = answer["meanwhile"].as_str() {
                        chat.add(words);
                    }
                    let reply = if answer["fails"] == true {
                        Reply::Failed
                    } else if answer["cancelled"] == true {
                        Reply::Cancelled
                    } else {
                        Reply::Said(answer["says"].clone())
                    };
                    check.answered(&reply, &chat.now(), is_file)
                }
            };
        };
        let mut intent = check.metrics.clone();
        intent.shift_remove("elapsed_ms");
        found.push(json!({"label": label, "task": check.work.task.0, "intent": intent}));
    }
    json!({"asked": asked, "found": found})
}

/// Whether a standing instruction is kept, or what the model reads instead.
pub fn instruction(case: &Value) -> Value {
    let given = &case["request"];
    let is = |key: &str| given[key] == true;
    let mut request = Request {
        foreign: is("foreign"),
        scheduled: is("scheduled"),
        noted: text(&given["noted"]),
        words: vec![text(&case["words"])],
        keeps: 200_000,
        ..Request::default()
    };
    for one in given["then"].as_array().into_iter().flatten() {
        let heard = Heard {
            origin: text(&one["read"]),
            text: text(&one["text"]),
            listing: false,
            entries: vec![],
            prose: String::new(),
        };
        request.saw(heard, HashSet::new());
    }
    let (scope, args) = (case["scope"].as_str(), case["args"].as_object().unwrap());
    match instruction::refuses(&work(case), scope, &request, args, "drops") {
        Some(text) => json!({"runs": false, "text": text}),
        None => json!({"runs": true}),
    }
}
