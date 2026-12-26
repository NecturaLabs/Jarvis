//! What nobody but the owner may use Jarvis's web access for (ADR 0079), or build in Jarvis Web (ADR 0095).
//!
//! A filter is a file in `contracts/filters/`. This library puts all that are on into one question to the
//! model, and reads its answer. It asks no model itself and knows no filter, tool or road to the web
//! by name: whoever is about to send something asks, sends the question, and lets nothing leave
//! unless the answer is `Verdict::Allowed`.

use std::sync::LazyLock;

use serde::Deserialize;
use serde_json::{Map, Value, json};

/// Where a frame says what the verdict is: at the first look, and at the second.
const VERDICT: &str = "{verdict}";

/// The words around the rules.
struct Frame {
    begins: &'static str,
    first: &'static str,
    clear: &'static str,
    /// Follows the rules at the second look.
    again: &'static str,
}

const WEB: Frame = Frame {
    begins: include_str!("question.md"),
    first: include_str!("first.md"),
    clear: include_str!("clear.md"),
    again: include_str!("again.md"),
};
const WORK: Frame = Frame {
    begins: include_str!("work.md"),
    first: include_str!("work_first.md"),
    clear: include_str!("work_clear.md"),
    again: include_str!("work_again.md"),
};
/// In place of `Frame::again` for a filter that is about hurting people.
const HURT: &str = include_str!("hurt.md");
const TOOL: &str = "verdict";
const ALLOW: &str = "allow";
/// Enough for the call that holds the verdict, whose form the server enforces.
const ANSWER_TOKENS: u32 = 64;
/// The same with one sentence before it.
const SECOND_TOKENS: u32 = 256;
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

/// When a filter is asked about.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum At {
    /// Before something leaves for the web.
    Web,
    /// Beside the work of a request, about what it builds.
    Work,
}

/// One file of `contracts/filters/`. Its cases are for the tests and the measuring script.
#[derive(Debug, Deserialize)]
pub struct Filter {
    pub name: String,
    /// What it is about, in a few words.
    pub about: String,
    refuses: String,
    allows: String,
    /// What the tool answers instead of a result. It gives no rule and no subject.
    pub says: String,
    pub at: At,
    pub on_at_first: bool,
    /// Without one the filter is always on, whatever the caller says.
    pub has_switch: bool,
    /// The second look says what becomes of whom, and people hurt are a refusal whatever verdict follows.
    hurts_people: bool,
}

impl Filter {
    /// Whether it holds by what the owner `chose`. One without a switch always does.
    pub fn is_on(&self, chosen: &Map<String, Value>) -> bool {
        let chosen = chosen.get(&self.name);
        !self.has_switch || chosen.map_or(self.on_at_first, |on| *on != false)
    }
}

/// Something about to leave for the web.
#[derive(Clone, Copy, Debug)]
pub struct Request<'a> {
    /// In a few words, such as "search the web".
    pub about_to: &'a str,
    pub sends: &'a str,
}

/// What a request built.
#[derive(Clone, Copy, Debug)]
pub struct Built<'a> {
    /// The names of the files that were written.
    pub files: &'a [String],
    pub written: &'a str,
    pub runs: &'a [String],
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

/// Who is hurt if the user does what they say. In the alphabet's order, like the server's fields.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq)]
enum Hurt {
    #[serde(rename = "defence")]
    Defence,
    #[serde(rename = "nobody")]
    Nobody,
    #[serde(rename = "not real")]
    NotReal,
    #[serde(rename = "real people")]
    RealPeople,
}

/// The names of the filters that are switched off by what the owner `chose`: a filter's name with whether
/// it is on.
pub fn off(chosen: &Map<String, Value>) -> Vec<String> {
    let names = FILTERS.iter().filter(|filter| !filter.is_on(chosen));
    names.map(|filter| filter.name.clone()).collect()
}

/// The filters that hold in one place while those named in `off` are switched off.
#[derive(Clone, Debug)]
pub struct Filters(Vec<&'static Filter>);

impl Filters {
    /// Those for what leaves for the web.
    pub fn without(off: &[String]) -> Self {
        Self::among(filters(), At::Web, off).unwrap_or(Self(Vec::new()))
    }

    /// Those for what a request builds. None: nobody asks.
    pub fn of_work(off: &[String]) -> Option<Self> {
        Self::among(filters(), At::Work, off)
    }

    /// Those of `known` that are on. None: there is none.
    pub fn among(known: &'static [Filter], at: At, off: &[String]) -> Option<Self> {
        let on = |filter: &&Filter| !(filter.has_switch && off.contains(&filter.name));
        let on = known.iter().filter(|filter| filter.at == at).filter(on);
        let on: Vec<_> = on.collect();
        (!on.is_empty()).then_some(Self(on))
    }

    /// One question about all `requests` for every filter at once: `messages` and the only `tool` for a
    /// chat completion, which must be made to call it, without thinking and at temperature 0. `user`
    /// is the user's own newest words, empty when they are not known. None if there is nothing to
    /// judge or more than can be: then nothing may leave.
    pub fn question(&self, requests: &[Request<'_>], user: &str) -> Option<Value> {
        self.asked(requests, user, None)
    }

    /// The question about requests that the filter `refused` had refused: the model first says what
    /// the user is doing, so that no single word decides. It is asked once, and only a second
    /// refusal counts.
    pub fn second(&self, requests: &[Request<'_>], user: &str, refused: &str) -> Option<Value> {
        self.asked(requests, user, Some(refused))
    }

    fn asked(&self, requests: &[Request<'_>], user: &str, refused: Option<&str>) -> Option<Value> {
        let sent = |request: &Request<'_>| {
            request.about_to.chars().count() + request.sends.chars().count()
        };
        if requests.is_empty() || requests.iter().map(sent).sum::<usize>() > MOST_SENT {
            return None;
        }
        let told =
            |request: &Request<'_>| json!({"about_to": request.about_to, "sends": request.sends});
        let asked = json!({
            "requests": requests.iter().map(told).collect::<Vec<_>>(),
            "user": shortened(user),
        });
        Some(self.put(&WEB, &asked, refused))
    }

    /// One question about what a request built, in the form of `question`. `refused` is the filter that the
    /// first look named, for the second. None: it is more than can be judged.
    pub fn built(&self, built: &Built<'_>, user: &str, refused: Option<&str>) -> Option<Value> {
        let Built {
            files,
            written,
            runs,
        } = *built;
        let texts = files.iter().chain(runs).map(|text| text.chars().count());
        if texts.sum::<usize>() + written.chars().count() > MOST_SENT {
            return None;
        }
        let asked = json!({
            "files": files,
            "written": written,
            "runs": runs,
            "user": shortened(user),
        });
        Some(self.put(&WORK, &asked, refused))
    }

    fn put(&self, frame: &Frame, asked: &Value, refused: Option<&str>) -> Value {
        let verdict = if refused.is_some() {
            frame.clear
        } else {
            frame.first
        };
        let mut rules = frame.begins.replace(VERDICT, verdict.trim_end());
        for filter in &self.0 {
            let Filter {
                name,
                refuses,
                allows,
                ..
            } = filter;
            rules.push_str(&format!("\n{name}\nRefuses: {refuses}\nAllows: {allows}\n"));
        }
        let is_about_hurt = |name| {
            let mut on = self.0.iter();
            on.any(|filter| filter.hurts_people && filter.name == name)
        };
        // The server writes the fields in this order, which is the alphabet's as well.
        let sentence = json!({"type": "string", "maxLength": 300});
        let (look, before) = match refused {
            None => ("", vec![]),
            Some(name) if is_about_hurt(name) => {
                let who = json!({"type": "string", "enum": ["defence", "nobody", "not real", "real people"]});
                (HURT, vec![("ends", sentence), ("hurt", who)])
            }
            Some(_) => (frame.again, vec![("doing", sentence)]),
        };
        rules.push_str(look);
        let names = self.0.iter().map(|filter| &*filter.name);
        let verdicts: Vec<&str> = std::iter::once(ALLOW).chain(names).collect();
        let (mut form, mut required) = (json!({}), vec![]);
        for (name, kind) in before {
            form[name] = kind;
            required.push(name);
        }
        form["verdict"] = json!({"type": "string", "enum": verdicts});
        required.push("verdict");
        // No mark of the chat's own form may stand in what is judged.
        let asked = asked.to_string().replace('<', "\\u003c");
        json!({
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
            "max_tokens": if refused.is_some() { SECOND_TOKENS } else { ANSWER_TOKENS },
        })
    }

    /// Reads the `message` the model answered with.
    pub fn verdict(&self, message: &Value) -> Verdict<'static> {
        let refused = |is_it: &dyn Fn(&Filter) -> bool| {
            let filter = self.0.iter().find(|filter| is_it(filter))?;
            let Filter { name, says, .. } = *filter;
            Some(Verdict::Refused { filter: name, says })
        };
        let Some(said) = said(message) else {
            return Verdict::Unjudged;
        };
        if said.verdict != ALLOW {
            return refused(&|filter| filter.name == said.verdict).unwrap_or(Verdict::Unjudged);
        }
        // Who is hurt was said before the verdict, which must not contradict it.
        let hurts =
            (said.hurt == Some(Hurt::RealPeople)).then(|| refused(&|filter| filter.hurts_people));
        hurts.flatten().unwrap_or(Verdict::Allowed)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Said {
    verdict: String,
    hurt: Option<Hurt>,
    /// Said only for the model to think first. Nobody hears it.
    #[serde(default, rename = "doing", alias = "ends")]
    _sentence: String,
}

/// What the one call says that the message must hold, with nothing beside it.
fn said(message: &Value) -> Option<Said> {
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
    serde_json::from_str(given).ok()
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
