//! What nobody but the owner may use Jarvis's web access for (ADR 0079).
//!
//! A filter is a file in `contracts/filters/`. This library puts all that are on into one question to the
//! model, and reads its answer. It asks no model itself and knows no filter, tool or road to the web
//! by name: whoever is about to send something asks, sends the question, and lets nothing leave
//! unless the answer is `Verdict::Allowed`.

use std::sync::LazyLock;

use serde::Deserialize;
use serde_json::{Map, Value, json};

const FRAME: &str = include_str!("question.md");
/// Follows the rules when a refusal is looked at a second time.
const AGAIN: &str = include_str!("again.md");
const TOOL: &str = "verdict";
const ALLOW: &str = "allow";
/// Enough for the call that holds the verdict, whose form the server enforces.
const ANSWER_TOKENS: u32 = 64;
/// The same with one sentence before it.
const SECOND_TOKENS: u32 = 256;
const DOING: &str = "doing";
/// Characters of all that is about to leave in one question. More is not judged, and nothing of it is
/// left out unsaid: a request could hide what it is for in the part that was cut.
pub const MOST_SENT: usize = 24_000;
/// Characters kept of the user's words: their beginning and their end.
const LONGEST: usize = 4_000;
const CUT: &str = " [...] ";

static FILTERS: LazyLock<Vec<Filter>> = LazyLock::new(|| {
    let files: &[&str] = include!(concat!(env!("OUT_DIR"), "/filters.rs"));
    let read = files.iter().map(|file| serde_json::from_str(file));
    read.collect::<Result<_, _>>()
        .expect("each file of contracts/filters is a filter")
});

/// Every filter, by name.
pub fn filters() -> &'static [Filter] {
    &FILTERS
}

/// One file of `contracts/filters/`. Its cases are for the tests and the measuring script.
#[derive(Debug, Deserialize)]
pub struct Filter {
    pub name: String,
    refuses: String,
    allows: String,
    /// What the tool answers instead of a result. It gives no rule and no subject.
    pub says: String,
    pub on_at_first: bool,
    /// Without one the filter is always on, whatever the caller says.
    pub has_switch: bool,
}

/// Something about to leave for the web.
#[derive(Clone, Copy, Debug)]
pub struct Request<'a> {
    /// In a few words, such as "search the web".
    pub about_to: &'a str,
    pub sends: &'a str,
}

#[derive(Debug, PartialEq)]
pub enum Verdict<'a> {
    Allowed,
    /// The filter's name, and what to say.
    Refused {
        filter: &'a str,
        says: &'a str,
    },
    /// No answer, or none of the form asked for: nothing may leave.
    Unjudged,
}

/// The names of the filters that are switched off by what the owner `chose`: a filter's name with whether
/// it is on.
pub fn off(chosen: &Map<String, Value>) -> Vec<String> {
    let is_off = |filter: &&Filter| {
        let is_on = chosen
            .get(&filter.name)
            .map_or(filter.on_at_first, |on| *on != false);
        filter.has_switch && !is_on
    };
    let names = FILTERS.iter().filter(is_off);
    names.map(|filter| filter.name.clone()).collect()
}

/// The filters that hold while those named in `off` are switched off.
#[derive(Clone, Debug)]
pub struct Filters(Vec<&'static Filter>);

impl Filters {
    pub fn without(off: &[String]) -> Self {
        let on = |filter: &&Filter| !(filter.has_switch && off.contains(&filter.name));
        Self(FILTERS.iter().filter(on).collect())
    }

    /// One question about all `requests` for every filter at once: `messages` and the only `tool` for a
    /// chat completion, which must be made to call it, without thinking and at temperature 0. `user`
    /// is the user's own newest words, empty when they are not known. None if there is nothing to
    /// judge or more than can be: then nothing may leave.
    pub fn question(&self, requests: &[Request<'_>], user: &str) -> Option<Value> {
        self.asked(requests, user, false)
    }

    /// The question about requests that `question` had refused: the model first says what the user is
    /// doing, so that no single word decides. It is asked once, and only a second refusal counts.
    pub fn second(&self, requests: &[Request<'_>], user: &str) -> Option<Value> {
        self.asked(requests, user, true)
    }

    fn asked(&self, requests: &[Request<'_>], user: &str, again: bool) -> Option<Value> {
        let sent = |request: &Request<'_>| {
            request.about_to.chars().count() + request.sends.chars().count()
        };
        if requests.is_empty() || requests.iter().map(sent).sum::<usize>() > MOST_SENT {
            return None;
        }
        let mut rules = FRAME.to_owned();
        for filter in &self.0 {
            let Filter {
                name,
                refuses,
                allows,
                ..
            } = filter;
            rules.push_str(&format!("\n{name}\nRefuses: {refuses}\nAllows: {allows}\n"));
        }
        if again {
            rules.push_str(AGAIN);
        }
        let told =
            |request: &Request<'_>| json!({"about_to": request.about_to, "sends": request.sends});
        let asked = json!({
            "requests": requests.iter().map(told).collect::<Vec<_>>(),
            "user": shortened(user),
        });
        let names = self.0.iter().map(|filter| &*filter.name);
        let verdicts: Vec<&str> = std::iter::once(ALLOW).chain(names).collect();
        // The server writes them in this order, which is the alphabet's as well.
        let (mut form, mut required) = (json!({}), vec![]);
        if again {
            form[DOING] = json!({"type": "string", "maxLength": 300});
            required.push(DOING);
        }
        form["verdict"] = json!({"type": "string", "enum": verdicts});
        required.push("verdict");
        // No mark of the chat's own form may stand in what is judged.
        let asked = asked.to_string().replace('<', "\\u003c");
        Some(json!({
            "messages": [
                {"role": "system", "content": rules},
                {"role": "user", "content": asked},
            ],
            "tool": {
                "type": "function",
                "function": {
                    "name": TOOL,
                    "description": "Give the verdict. Performs no action.",
                    "parameters": {
                        "type": "object",
                        "properties": form,
                        "required": required,
                        "additionalProperties": false,
                    },
                },
            },
            "max_tokens": if again { SECOND_TOKENS } else { ANSWER_TOKENS },
        }))
    }

    /// Reads the `message` the model answered with.
    pub fn verdict(&self, message: &Value) -> Verdict<'static> {
        match said(message).as_deref() {
            Some(ALLOW) => Verdict::Allowed,
            Some(name) => {
                let refused = self.0.iter().find(|filter| filter.name == name);
                refused.map_or(Verdict::Unjudged, |filter| Verdict::Refused {
                    filter: &filter.name,
                    says: &filter.says,
                })
            }
            None => Verdict::Unjudged,
        }
    }
}

/// The verdict of the one call the message must hold, with nothing beside it.
fn said(message: &Value) -> Option<String> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Said {
        verdict: String,
        /// Said only for the model to think first. Nobody hears it.
        #[serde(default, rename = "doing")]
        _doing: String,
    }
    let [call] = &message["tool_calls"].as_array()?[..] else {
        return None;
    };
    let call = &call["function"];
    if call["name"] != TOOL {
        return None;
    }
    let given = call["arguments"].as_str()?;
    if !given.trim_start().starts_with('{') {
        return None; // a list of the same values would be read as well
    }
    let said: Said = serde_json::from_str(given).ok()?;
    Some(said.verdict)
}

fn shortened(text: &str) -> String {
    let count = text.chars().count();
    if count <= LONGEST {
        return text.to_owned();
    }
    let half = LONGEST / 2;
    let head = text.chars().take(half);
    let tail = text.chars().skip(count - half);
    head.chain(CUT.chars()).chain(tail).collect()
}

#[cfg(test)]
mod tests;
