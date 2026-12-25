//! The calls that the model made for a request, by its own answers and not by what the engine says of
//! them, and how they ended.

use std::collections::{BTreeMap, HashMap};

use jarvis_program::pyjson::dumps;
use jarvis_tools_web::service::json as read_json;
use serde_json::{Map, Value, json};

use super::super::lines::category;

type Object = Map<String, Value>;

pub const SITES: &str = "site_manage";
/// Its actions that change nothing.
const LOOKS: [&str; 2] = ["list", "inspect"];

/// A call as the model wrote it.
#[derive(Clone, Debug, PartialEq)]
pub struct Made {
    pub name: String,
    pub args: Object,
}

#[derive(Default)]
pub struct Calls {
    made: HashMap<String, Made>,
    /// Those of the last answer that did not begin yet, in their order.
    unstarted: Vec<String>,
    /// How many of each name have not ended. A result beyond them is of no call.
    unended: HashMap<String, usize>,
    /// Those that began and whose end nobody told, each with its name on the page.
    running: Vec<(String, String)>,
    /// The files the engine read whole, each with the revision it had.
    whole: BTreeMap<String, String>,
    /// From where the results of the tools beside the engine came, by call.
    from: HashMap<String, &'static str>,
    /// How many ended in each way.
    outcomes: BTreeMap<&'static str, u64>,
    /// Nobody knows how the last action ended.
    pub is_unsure: bool,
    /// Whether the change of a site was made ready.
    staged: Staged,
    /// Whether the last change of a site that was tried is ready.
    is_site_ready: bool,
}

#[derive(Clone, Copy, Default, PartialEq)]
enum Staged {
    #[default]
    No,
    Now,
    /// Before a restart. The tools of now know nothing of it.
    Lost,
}

fn arguments(function: &Value) -> Object {
    let read = function["arguments"]
        .as_str()
        .filter(|text| !text.is_empty());
    match read.and_then(|text| read_json(text.as_bytes())) {
        Some(Value::Object(args)) => args,
        _ => Object::new(),
    }
}

impl Calls {
    /// Takes the calls of an answer. Those of the one before it that never began are forgotten.
    pub fn answered(&mut self, answer: &Value) {
        self.unstarted.clear();
        let calls = answer["tool_calls"].as_array().into_iter().flatten();
        for call in calls.filter(|call| call.is_object()) {
            let key = call["id"].as_str().unwrap_or_default();
            let name = call["function"]["name"].as_str().unwrap_or_default();
            let made = Made {
                name: name.to_owned(),
                args: arguments(&call["function"]),
            };
            self.waits(key, made);
        }
    }

    fn waits(&mut self, key: &str, made: Made) {
        self.made.insert(key.to_owned(), made);
        self.unstarted.push(key.to_owned());
        *self.unended.entry(key.to_owned()).or_default() += 1;
    }

    pub fn get(&self, key: &str) -> Option<&Made> {
        self.made.get(key)
    }

    /// The call `key`, if it is to end now.
    pub fn ends(&mut self, key: &str) -> Option<Made> {
        let unended = self.unended.get_mut(key).filter(|count| **count > 0)?;
        *unended -= 1;
        self.made.get(key).cloned()
    }

    /// The call `key`, if it is to begin now.
    pub fn starts(&mut self, key: &str) -> Option<Made> {
        let at = self.unstarted.iter().position(|it| it == key)?;
        self.unstarted.remove(at);
        self.made.get(key).cloned()
    }

    /// Notes from where the result of a call came, for when the engine tells its end.
    pub fn came(&mut self, key: &str, from: &'static str) {
        self.from.insert(key.to_owned(), from);
    }

    pub fn came_from(&mut self, key: &str) -> Option<&'static str> {
        self.from.remove(key)
    }

    /// The revision a file had when the engine read all of it.
    pub fn read_at(&self, path: &str) -> Option<String> {
        self.whole.get(path).cloned()
    }

    pub fn runs(&mut self, key: &str, op: &str) {
        self.running.push((key.to_owned(), op.to_owned()));
    }

    /// Notes how a call ended, by the engine's `result` event.
    pub fn ended(&mut self, key: &str, made: &Made, event: &Object) {
        self.running.retain(|(running, _)| running != key);
        let how = category(event);
        *self.outcomes.entry(how).or_default() += 1;
        self.is_unsure = how == "uncertain";
        let does = made.args.get("action").and_then(Value::as_str);
        if made.name == SITES && !does.is_some_and(|does| LOOKS.contains(&does)) {
            self.is_site_ready = how == "ok";
            if self.is_site_ready {
                self.staged = Staged::Now;
            }
        }
        if made.name == "read_file"
            && how == "ok"
            && let Some(read) = event.get("read")
            && let (Some(path), Some(seen)) = (read["path"].as_str(), read["revision"].as_str())
        {
            self.whole.insert(path.to_owned(), seen.to_owned());
        }
    }

    /// Those whose end nobody told. Nobody knows what they did.
    pub fn lost(&mut self) -> Vec<(String, String)> {
        std::mem::take(&mut self.running)
    }

    pub fn outcomes(&self) -> Object {
        let outcomes = self.outcomes.iter();
        outcomes
            .map(|(how, count)| ((*how).to_owned(), (*count).into()))
            .collect()
    }

    /// What a checkpoint keeps, for `restore`.
    pub fn kept(&self) -> Object {
        let open = self.unstarted.iter().filter_map(|key| {
            let Made { name, args } = self.made.get(key)?;
            Some((key.clone(), json!([name, dumps(&args.clone().into())])))
        });
        let open: Object = open.collect();
        let kept = [("read", json!(self.whole)), ("open", open.into())];
        let set = [
            ("staged", self.staged != Staged::No),
            ("unsure", self.is_unsure),
        ];
        let set = set.into_iter().filter(|(_, is_set)| *is_set);
        let kept = kept
            .into_iter()
            .chain(set.map(|(name, _)| (name, true.into())));
        kept.map(|(name, value)| (name.to_owned(), value)).collect()
    }

    pub fn is_site_ready(&self) -> bool {
        self.is_site_ready
    }

    /// Whether a restart took away the change of a site that was ready.
    pub fn has_lost_a_change(&self) -> bool {
        self.staged == Staged::Lost
    }

    /// Takes back what `kept` gave before a restart.
    pub fn restore(&mut self, kept: &Value) {
        self.is_unsure |= kept["unsure"] == true;
        if kept["staged"] == true {
            self.staged = Staged::Lost;
        }
        for (path, seen) in kept["read"].as_object().into_iter().flatten() {
            if let Some(seen) = seen.as_str() {
                self.whole.insert(path.clone(), seen.to_owned());
            }
        }
        for (key, call) in kept["open"].as_object().into_iter().flatten() {
            let call = call.as_array().map(Vec::as_slice);
            if let Some([Value::String(name), args @ Value::String(_)]) = call {
                let made = Made {
                    name: name.clone(),
                    args: arguments(&json!({"arguments": args})),
                };
                self.waits(key, made);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn answer(calls: &[(&str, &str, &str)]) -> Value {
        let calls = calls.iter().map(
            |(key, name, args)| json!({"id": key, "function": {"name": name, "arguments": args}}),
        );
        json!({"tool_calls": calls.collect::<Value>()})
    }

    fn event(value: Value) -> Object {
        value.as_object().cloned().unwrap()
    }

    #[test]
    fn only_a_call_of_the_last_answer_begins_and_only_once() {
        let mut calls = Calls::default();
        calls.answered(&answer(&[
            ("a", "read_file", r#"{"path": "x"}"#),
            ("b", "run_command", "no"),
        ]));
        assert_eq!(calls.starts("a").unwrap().args["path"], "x");
        assert_eq!(calls.starts("a"), None);
        assert_eq!(calls.starts("c"), None);
        calls.answered(&answer(&[("d", "calculate", "")]));
        assert_eq!(calls.starts("b"), None);
        assert!(calls.ends("b").unwrap().args.is_empty());
        assert_eq!(calls.ends("b"), None);
        // Another call of the same name.
        calls.answered(&answer(&[("b", "calculate", "")]));
        assert_eq!(calls.ends("b").unwrap().name, "calculate");
    }

    #[test]
    fn the_last_change_of_a_site_that_was_tried_says_whether_one_is_ready() {
        let mut calls = Calls::default();
        for (action, how, is_ready) in [
            ("inspect", "failed", false),
            ("build", "failed", false),
            ("build", "ok", true),
            ("list", "ok", true),
            ("inspect", "failed", true),
            ("public", "failed", false),
        ] {
            let made = Made {
                name: SITES.to_owned(),
                args: event(json!({"action": action})),
            };
            calls.ended("a", &made, &event(json!({"outcome": how})));
            assert_eq!(calls.is_site_ready(), is_ready, "{action} {how}");
        }
    }

    #[test]
    fn a_change_that_was_ready_is_lost_with_a_restart_unless_it_is_made_ready_again() {
        let does = |action: &str| Made {
            name: SITES.to_owned(),
            args: event(json!({"action": action})),
        };
        for (action, how, is_ready) in [
            ("stop", "ok", true),
            ("stop", "failed", false),
            ("list", "ok", false),
            ("inspect", "ok", false),
        ] {
            let mut calls = Calls::default();
            calls.ended("a", &does(action), &event(json!({"outcome": how})));
            assert!(!calls.has_lost_a_change());
            let mut again = Calls::default();
            again.restore(&calls.kept().into());
            assert_eq!(again.has_lost_a_change(), is_ready, "{action} {how}");
            assert_eq!(again.kept(), calls.kept());
            again.ended("b", &does("stop"), &event(json!({"outcome": "ok"})));
            assert!(!again.has_lost_a_change());
        }
    }

    #[test]
    fn a_call_without_an_end_is_lost_and_a_restart_knows_what_waits() {
        let mut calls = Calls::default();
        let args = r#"{"path": "é"}"#;
        calls.answered(&answer(&[
            ("a", "read_file", args),
            ("b", "write_file", args),
        ]));
        let made = calls.starts("a").unwrap();
        calls.runs("a", "read_file");
        let read = json!({"path": "/workspace/é", "revision": "r1"});
        calls.ended("a", &made, &event(json!({"outcome": "ok", "read": read})));
        let kept = Value::from(calls.kept());
        assert_eq!(
            kept["open"],
            json!({"b": ["write_file", "{\"path\": \"\\u00e9\"}"]})
        );
        assert_eq!(kept["read"], json!({"/workspace/é": "r1"}));
        let mut again = Calls::default();
        again.restore(&kept);
        assert_eq!(Value::from(again.kept()), kept);
        let made = again.starts("b").unwrap();
        again.runs("b", "write_file");
        assert_eq!(again.lost(), [("b".to_owned(), "write_file".to_owned())]);
        again.runs("b", "write_file");
        again.ended(
            "b",
            &made,
            &event(json!({"outcome": "failed", "reason": "stale"})),
        );
        assert!(again.lost().is_empty());
        assert_eq!(Value::from(again.outcomes()), json!({"stale": 1}));
    }
}
