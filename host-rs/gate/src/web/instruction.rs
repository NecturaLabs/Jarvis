//! A standing instruction for later chats: kept only in the user's own words.

use std::sync::LazyLock;

use fancy_regex::Regex;
use jarvis_grounding::{Side, casefold, digit, split};
use serde_json::Value;

use super::{
    allow::{Work, is_something},
    check::is_space,
    refused,
    words::pattern,
};
use crate::{
    Args, Request,
    facts::{FACTS, lists},
    shown,
};

const TARGET: &str = r"(?:saved |standing )?(?:note|instruction){space}*#?([0-9]{1,3})";
/// "remember that …", before what is to be kept.
static LEAD: LazyLock<Regex> = LazyLock::new(|| {
    pattern(
        r"(?i)^{space}*(?:(?:please{space}+)?remember{space}+(?:that{space}+)?|(?:זכור|תזכור){space}+(?:ש)?)",
    )
});
static REMOVE: LazyLock<Regex> = LazyLock::new(|| {
    pattern(&format!(
        r"(?i)^(?:(?:please{{space}}+)?(?:forget|remove|delete) {TARGET}(?:,? please)?[.!]?)$"
    ))
});
static REPLACE: LazyLock<Regex> = LazyLock::new(|| {
    pattern(&format!(
        r"(?is)^(?:(?:please{{space}}+)?replace {TARGET}{{space}}*(?::|with){{space}}*(.+))$"
    ))
});
/// The same three in Hebrew: remove, forget, cancel, replace or update a numbered instruction.
static HEBREW: LazyLock<Regex> = LazyLock::new(|| {
    pattern(concat!(
        r"^(?:(?:מחק|הסר|שכח|בטל|החלף|עדכן){space}+(?:את{space}+)?(?:ה?הוראה|העדפה|כלל){space}*",
        r"#?({digit}{1,3})(?:{space}*(?::|ב-|ל-){space}*(.+))?[.!]?)$"
    ))
});

fn note_text(text: &str) -> String {
    let text = casefold(text.trim_matches([' ', '\t', '\r', '\n', '.', '"']));
    let words: Vec<_> = split(Side::Host, &text).collect();
    words.join(" ")
}

/// Whether the words are exactly this instruction, or remove or replace this one by its number.
pub fn is_bound(words: &str, args: &Args) -> bool {
    let given = args.get("note").filter(|note| is_something(note));
    let note = args
        .get("note")
        .map(|note| note_text(&shown::text(note)))
        .unwrap_or_default();
    let remove = match args.get("remove") {
        None => 0,
        Some(Value::Bool(yes)) => i64::from(*yes),
        Some(number) => match number.as_i64() {
            Some(number) => number,
            None => return false,
        },
    };
    let words = words.trim_matches(is_space);
    // The number, and the text that follows it, of each shape that the words have.
    let found = |pattern: &Regex| {
        let found = pattern.captures(words).ok().flatten()?;
        let digits = found.get(1)?.as_str().chars();
        let number = digits.fold(0, |sum, c| {
            sum * 10 + digit(Side::Host, c).unwrap_or_default()
        });
        Some((number, found.get(2).map(|text| note_text(text.as_str()))))
    };
    let is = |(number, text): (i64, Option<String>)| {
        remove == number
            && match text {
                None => given.is_none(),
                Some(text) => !note.is_empty() && note == text,
            }
    };
    let numbered = [&HEBREW, &REMOVE, &REPLACE]
        .into_iter()
        .find_map(|pattern| found(pattern));
    if let Some(numbered) = numbered {
        return is(numbered);
    }
    if remove != 0 || note.is_empty() {
        return false;
    }
    let after = words.split_once(':').map_or("", |(_, after)| after);
    let without = LEAD.try_replacen(words, 1, "").unwrap_or_default();
    [words, after, &without]
        .into_iter()
        .any(|text| note_text(text) == note)
}

/// Why a standing instruction is not kept; nothing when it is. `scope` is the check's label, and `drops`
/// the argument with the notes that saving this one would push out.
pub fn refuses(
    work: &Work,
    scope: Option<&str>,
    request: &Request,
    args: &Args,
    drops: &str,
) -> Option<&'static str> {
    let asked = !request.foreign && !matches!(&*request.noted, "timed_out" | "closed");
    let outside = |origin: &String| !lists(&FACTS.origins.remembered, origin);
    if !asked || request.scheduled || request.outside.iter().any(outside) {
        return Some(refused("instruction"));
    }
    if scope.is_none_or(|scope| scope != "PREFERENCE" && !work.task.is("preference")) {
        return Some(refused("instruction"));
    }
    if !is_bound(&request.owner(), args) {
        return Some(refused("exact"));
    }
    let room = usize::from(args.get("remove").is_some_and(is_something));
    let dropped = args
        .get(drops)
        .and_then(Value::as_array)
        .map_or(0, Vec::len);
    (dropped > room).then(|| refused("full"))
}
