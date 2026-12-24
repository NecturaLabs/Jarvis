//! What Jarvis's own answers are checked for: a stock interjection before one and a stock offer
//! after it, and two claims.
//!
//! The guard on the edges drops only those two and never touches the middle, a sentence with a fact in it, or an answer
//! that would be left empty. Its words are what Jarvis says, never what the user says, and stand in
//! `contracts/replies.json` for both sides.
use regex::Regex;
use serde_json::Value;
use std::sync::LazyLock;

static REPLIES: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(jarvis_contracts::REPLIES).expect("contracts/replies.json is JSON")
});

/// What a call of a tool is answered whose group was not loaded yet.
pub(crate) fn not_loaded(tool: &str, group: &str) -> String {
    let said = REPLIES["calls"]["not_loaded"].as_str().unwrap_or_default();
    said.replace("{tool}", tool).replace("{group}", group)
}

fn ignoring_case(source: &str) -> Regex {
    Regex::new(&format!("(?is){source}")).expect("a pattern in contracts/replies.json")
}

fn one(name: &str) -> Regex {
    ignoring_case(REPLIES[name].as_str().unwrap_or_default())
}

/// The interjections, and what can stand before and after one.
fn lead(end: &str) -> Regex {
    let words = REPLIES["openers"].as_array().into_iter().flatten();
    let words: Vec<_> = words
        .filter_map(|word| word.as_str())
        .map(|word| regex::escape(word).replace(' ', r"\s+"))
        .collect();
    let words = words.join("|");
    ignoring_case(&format!(
        r"\A\s*(?:(?:oh|ah|well),?\s+)?(?:{words})(?:\s*[!.,:;—–-])+{end}"
    ))
}
static LEAD: LazyLock<Regex> = LazyLock::new(|| lead(r"\s+\S"));
/// The start of an answer that can still become one of them.
static LEAD_OPEN: LazyLock<Regex> = LazyLock::new(|| lead(r"\s*\z"));
static OFFER: LazyLock<Regex> = LazyLock::new(|| {
    let offer = REPLIES["offer"].as_str().unwrap_or_default();
    ignoring_case(&format!(r"\A(?:{offer})[.!?]*\z"))
});

/// The text without a stock interjection before the answer. Safe on a growing text: what it drops
/// from the start of one it drops from every longer one that begins the same.
pub fn without_lead(text: &str) -> String {
    let Some(found) = LEAD.find(text) else {
        return text.to_owned();
    };
    // The match ends with the first letter of the answer.
    let first = found.as_str().chars().next_back().unwrap_or_default();
    let rest = &text[found.end()..];
    format!("{}{rest}", first.to_uppercase())
}

/// Whether a growing answer can still open with one: until a sentence or clause in it has ended.
pub fn may_lead(text: &str) -> bool {
    static BREAK: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"[.!?,:;—–-]\s|\n").expect("fixed pattern"));
    LEAD_OPEN.is_match(text) || !BREAK.is_match(text)
}

/// Whether a sentence only offers more help or hopes it helped.
pub fn is_offer(sentence: &str) -> bool {
    static FACT: LazyLock<Regex> =
        LazyLock::new(|| Regex::new("[\\d\"“”`]").expect("fixed pattern"));
    let sentence = sentence.trim();
    !sentence.is_empty() && !FACT.is_match(sentence) && OFFER.is_match(sentence)
}

/// Whether an answer says that a program is open or running now.
pub fn tells_program_state(reply: &str) -> bool {
    static STATE: LazyLock<Regex> = LazyLock::new(|| one("program_state"));
    let reply = reply.replace('\u{2019}', "'");
    // "already open for" goes on to tell something else.
    let mut found = STATE.captures_iter(&reply);
    found.any(|found| found.name("then").is_none())
}

/// Whether an answer asks what the user meant by their words.
pub fn asks_what_was_meant(reply: &str) -> bool {
    static MEANT: LazyLock<Regex> = LazyLock::new(|| one("asked_meant"));
    MEANT.is_match(reply)
}

/// The whole answer without either.
pub fn trimmed(reply: &str) -> String {
    guarded(reply).0
}

/// The same, with the opener and the offer it lost. Each is empty where there was none.
pub fn guarded(reply: &str) -> (String, String, String) {
    static LAST: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"[.!?]\s+(\S[^.!?]*[.!?]*)\z").expect("fixed pattern"));
    let lead = LEAD.find(reply).map_or("", |found| found.as_str());
    // The match ends with the first letter of the answer.
    let lead = lead.trim_end_matches(|last: char| !last.is_whitespace());
    let lead = lead.trim().to_owned();
    let (mut reply, mut offer) = (without_lead(reply), String::new());
    let whole = reply.trim_end();
    let last = LAST.captures(whole).and_then(|found| found.get(1));
    if let Some(last) = last.filter(|last| is_offer(last.as_str())) {
        offer = last.as_str().to_owned();
        let kept = whole[..last.start()].trim_end().len();
        reply.truncate(kept);
    }
    (reply, lead, offer)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_answer_loses_only_its_stock_edges() {
        let cases = include_str!("../../../contracts/cases/replies.json");
        let cases: Vec<Value> = serde_json::from_str(cases).unwrap();
        for case in cases {
            let text = case["text"].as_str().unwrap();
            assert_eq!(trimmed(text), case["trimmed"], "{text:?}");
            assert_eq!(without_lead(text), case["without_lead"], "{text:?}");
            assert_eq!(may_lead(text), case["may_lead"], "{text:?}");
            assert_eq!(is_offer(text), case["offer"], "{text:?}");
            assert_eq!(tells_program_state(text), case["program_state"], "{text:?}");
            assert_eq!(asks_what_was_meant(text), case["asked_meant"], "{text:?}");
        }
    }
}
