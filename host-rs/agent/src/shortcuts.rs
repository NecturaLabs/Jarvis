//! Requests that need no model: "pause", "next song", "volume 40" (ADR 0004). `contracts/shortcuts.json`
//! has the exact words that mean a tool. A request that is nothing but such words goes straight to it, past
//! the same gate and audit log as a call that the model writes. Anything else, however close, is left to the
//! model, and so are typed words. No new ones are added (ADR 0013).

use std::sync::LazyLock;

use jarvis_gate::Args;
use jarvis_system::names::folded;
use regex::{Captures, Regex};
use serde::Deserialize;
use serde_json::Value;

#[derive(Deserialize)]
struct Contract {
    most_letters: usize,
    few_words: usize,
    minus: String,
    dropped: String,
    apostrophes: String,
    openers: String,
    closers: String,
    says: Vec<Said>,
}

#[derive(Deserialize)]
struct Said {
    tool: String,
    words: String,
    args: Args,
}

struct Shortcuts {
    said: Contract,
    minus: fancy_regex::Regex,
    dropped: Regex,
    openers: Regex,
    closers: Regex,
    words: Vec<Regex>,
}

static SHORTCUTS: LazyLock<Shortcuts> = LazyLock::new(|| {
    let said: Contract = serde_json::from_str(include_str!("../../../contracts/shortcuts.json"))
        .expect("the contracts are JSON of this form");
    let regex =
        |pattern: &str| Regex::new(pattern).expect("the patterns of the contracts are right");
    let words = said
        .says
        .iter()
        .map(|it| regex(&format!("^(?:{})$", it.words)));
    Shortcuts {
        minus: fancy_regex::Regex::new(&said.minus)
            .expect("the patterns of the contracts are right"),
        dropped: regex(&said.dropped),
        openers: regex(&said.openers),
        closers: regex(&said.closers),
        words: words.collect(),
        said,
    }
});

/// How far the way a request was made lets it do without the model.
#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Reach {
    /// Typed words, or a request that began over Jarvis's own speech.
    #[default]
    None,
    /// Heard without the wake word, so only words of two or more.
    MultiWord,
    /// Spoken to Jarvis after its wake word.
    Any,
}

/// The tool that a request means, with its arguments. Nobody checked them yet.
#[derive(Clone, Debug, PartialEq)]
pub struct Meant {
    pub tool: String,
    pub args: Args,
}

/// The bare words of a request: no punctuation, politeness or name of the assistant around them.
fn bare(text: &str, name: &str) -> String {
    let own = &*SHORTCUTS;
    let is_apostrophe = |letter| own.said.apostrophes.contains(letter);
    let words = |text: &str| {
        let words = own.dropped.replace_all(text, " ");
        words
            .split(' ')
            .filter(|word| !word.is_empty())
            .collect::<Vec<_>>()
            .join(" ")
    };
    let text = folded(text).replace(is_apostrophe, "");
    let text = own.minus.replace_all(&text, " minus ");
    let mut text = words(&text);
    let name = words(&folded(name));
    if !name.is_empty() {
        let called = ["hey ", "ok ", "okay "]
            .iter()
            .find_map(|call| text.strip_prefix(call));
        let called = called.into_iter().chain([&*text]);
        let rest = called
            .filter_map(|it| it.strip_prefix(&*name)?.strip_prefix(' '))
            .next();
        text = rest.unwrap_or(&text).to_owned();
        let before = text
            .strip_suffix(&*name)
            .and_then(|it| it.strip_suffix(' '));
        text = before.unwrap_or(&text).to_owned();
    }
    for _ in 0..2 {
        let rest = own.openers.replace(&text, "");
        text = own.closers.replace(&rest, "").trim().to_owned();
    }
    text
}

/// The arguments of a phrasing. `{"number": name}` is one that was said.
fn arguments(said: &Args, heard: &Captures<'_>) -> Args {
    let value = |value: &Value| -> Value {
        let number = value["number"].as_str().and_then(|name| heard.name(name));
        number.map_or_else(
            || value.clone(),
            |it| it.as_str().parse::<u64>().unwrap_or(u64::MAX).into(),
        )
    };
    said.iter()
        .map(|(name, it)| (name.clone(), value(it)))
        .collect()
}

/// The one offered tool that `text` plainly asks for, said to an assistant of this name. None leaves the
/// request to the model.
pub fn meant(
    text: &str,
    name: &str,
    reach: Reach,
    is_offered: impl Fn(&str) -> bool,
) -> Option<Meant> {
    let own = &*SHORTCUTS;
    if reach == Reach::None || text.chars().count() > own.said.most_letters {
        return None;
    }
    let text = bare(text, name);
    if reach == Reach::MultiWord && text.split(' ').count() < own.said.few_words {
        return None;
    }
    let mut found: Vec<Meant> = Vec::new();
    for (said, words) in own.said.says.iter().zip(&own.words) {
        if let Some(heard) = words.captures(&text).filter(|_| is_offered(&said.tool)) {
            let meant = Meant {
                tool: said.tool.clone(),
                args: arguments(&said.args, &heard),
            };
            if !found.contains(&meant) {
                found.push(meant);
            }
        }
    }
    found.pop().filter(|_| found.is_empty())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[derive(Deserialize)]
    struct Cases {
        name: String,
        cases: Vec<Case>,
    }

    #[derive(Deserialize)]
    struct Case {
        said: String,
        means: Option<Means>,
        /// Not enough words for one that was heard without the wake word.
        #[serde(default)]
        few: bool,
    }

    #[derive(Deserialize)]
    struct Means {
        tool: String,
        args: Args,
    }

    #[test]
    fn only_words_that_are_nothing_else_do_without_the_model() {
        let cases = include_str!("../../../contracts/cases/shortcuts.json");
        let Cases { name, cases } = serde_json::from_str(cases).unwrap();
        assert!(cases.len() > 200);
        for Case { said, means, few } in cases {
            let means = means.map(|it| Meant {
                tool: it.tool,
                args: it.args,
            });
            let of = |reach| meant(&said, &name, reach, |_| true);
            assert_eq!(of(Reach::Any), means, "{said:?}");
            assert_eq!(of(Reach::MultiWord), means.filter(|_| !few), "{said:?}");
            assert_eq!(of(Reach::None), None, "{said:?}");
        }
    }

    #[test]
    fn a_tool_that_is_switched_off_is_not_meant() {
        let offered = |tool: &str| tool != "spotify_pause";
        assert_eq!(meant("pause", "Jarvis", Reach::Any, offered), None);
        assert!(meant("next", "Jarvis", Reach::Any, offered).is_some());
    }
}
