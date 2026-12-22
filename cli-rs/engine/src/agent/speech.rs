//! Saying an answer sentence by sentence while the model still writes it.
//!
//! Only words that will be the answer are said: the text of the message, or the `reply` of a
//! `no_action` call that comes first. Each sentence passes the claim checks together with what was
//! said before it, and one that may not wait for the whole answer. Nothing is said twice.
use super::*;
use crate::{
    openers::{is_offer, may_lead, without_lead},
    sentences,
};
use std::borrow::Cow;

/// Characters said of an answer that is not whole yet.
const MOST: usize = 4000;

#[derive(Default, Serialize, Deserialize)]
#[serde(default)]
pub(super) struct Speech {
    /// The start of this answer that was said.
    spoken: String,
    /// What was said before it since the user's last words. The next answer may begin with it.
    heard: Vec<String>,
    /// What was said of this answer before its connection was lost.
    #[serde(skip)]
    lost: String,
    /// A sound plays that words between two calls would interrupt, so only a whole answer is said.
    whole: bool,
    #[serde(skip)]
    answer: Answer,
}

/// The answer that is being written.
#[derive(Default)]
struct Answer {
    source: Source,
    text: String,
    /// No more of this message is the answer.
    held: bool,
    /// The rest waits until the answer is whole.
    waits: bool,
    /// Where it goes on from what was said before is known.
    placed: bool,
    /// What earlier messages said of it.
    before: String,
    /// Something said in it tells of a deed.
    claimed: bool,
    begun: bool,
    cut: bool,
}
#[derive(Default, PartialEq)]
enum Source {
    #[default]
    Unknown,
    Text,
    /// The arguments of a `no_action` call.
    Reply,
}

/// What the words of an answer are checked against.
pub(super) struct Checks<'a> {
    pub(super) guard: &'a claims::Guard,
    /// Its earlier parts, when the length limit cut it.
    pub(super) earlier: &'a str,
    /// The conversation, while a time or temperature could still be a guess.
    pub(super) guesses: Option<&'a Value>,
    pub(super) unlooked: Unlooked,
    /// An answer may come as a `no_action` call.
    pub(super) replies: bool,
}

impl Speech {
    /// Another message of the model begins. Where it goes on with a cut answer, so does speech.
    /// With `again`, the connection was lost and the same message comes once more.
    pub(super) fn begin(&mut self, goes_on: bool, again: bool) {
        self.lost = if again {
            self.so_far().into_owned()
        } else {
            String::new()
        };
        if !goes_on {
            self.set_aside();
        }
        self.answer = Answer {
            begun: !self.spoken.is_empty(),
            before: self.spoken.clone(),
            ..Answer::default()
        };
    }
    fn set_aside(&mut self) {
        if !self.spoken.is_empty() {
            self.heard.push(std::mem::take(&mut self.spoken));
        }
    }
    /// The user added words, so what was said before them may be said again.
    pub(super) fn steered(&mut self) {
        *self = Self {
            whole: self.whole,
            ..Self::default()
        };
    }
    /// A sound plays from here on.
    pub(super) fn sounds(&mut self) {
        self.whole = true;
    }
    /// The user wants no answer. What was said and not heard yet goes, but not a sound.
    pub(super) fn quiet(&mut self, ui: &mut dyn Interaction) {
        if !self.whole {
            ui.emit(json!({"type":"hush"}));
        }
        ui.emit(json!({"type":"quiet"}));
        *self = Self::default();
    }
    /// What another process said since the checkpoint.
    pub(super) fn said(&mut self, words: Vec<String>) {
        if !words.is_empty() {
            self.heard.push(words.join(" "));
        }
    }
    /// What was said of the answer that was never finished.
    pub(super) fn so_far(&self) -> Cow<'_, str> {
        if self.spoken.starts_with(&self.lost) {
            Cow::from(&self.spoken)
        } else if self.lost.starts_with(&self.spoken) {
            Cow::from(&self.lost)
        } else {
            Cow::from(format!("{} {}", self.lost.trim_end(), self.spoken))
        }
    }
    /// The user stopped the finished answer where only this much of it was heard.
    pub(super) fn stopped_at(&mut self, heard: &str) {
        self.lost.clear();
        self.spoken = heard.trim().to_owned();
    }

    /// Take in a part of the message and say what is ready.
    pub(super) fn add(&mut self, delta: &Value, checks: &Checks<'_>, ui: &mut dyn Interaction) {
        if self.whole {
            return;
        }
        let answer = &mut self.answer;
        let mut part = delta["content"].as_str().unwrap_or_default();
        if answer.source == Source::Reply {
            part = "";
        } else if !part.is_empty() {
            answer.source = Source::Text;
            answer.text.push_str(part);
        }
        for call in delta["tool_calls"].as_array().into_iter().flatten() {
            let first = call["index"].as_u64().unwrap_or(0) == 0;
            let reply = answer.source == Source::Unknown
                && call["function"]["name"].as_str() == Some("no_action");
            if first && (reply || answer.source == Source::Reply) {
                answer.source = Source::Reply;
                part = call["function"]["arguments"].as_str().unwrap_or_default();
                answer.text.push_str(part);
            } else if answer.source == Source::Reply {
                // It may be a copy of the first call. That is known once the message is whole.
                answer.held = true;
                return;
            } else {
                self.stop(ui);
                return;
            }
        }
        // A sentence ends before a space. The first clause can end at a dash.
        if !self.spoken.is_empty() && !part.contains([' ', '\n', '\t', '\\']) {
            return;
        }
        if !part.is_empty() && !self.answer.held && !self.answer.waits {
            self.say_ready(checks, ui);
        }
    }

    /// Say no more of this message, as it is not the answer. Words of the message itself play to
    /// their end, but not a reply that was none, or a deed that the call now starting may be.
    pub(super) fn stop(&mut self, ui: &mut dyn Interaction) {
        self.answer.held = true;
        self.lost.clear();
        if self.answer.cut || self.spoken.is_empty() {
            return;
        }
        self.answer.cut = true;
        if self.answer.source == Source::Reply || self.answer.claimed {
            // Only what this message said goes unheard.
            self.spoken = std::mem::take(&mut self.answer.before);
            ui.emit(json!({"type":"hush"}));
        }
        self.set_aside();
    }

    /// Say what is left of the final answer.
    pub(super) fn finish(&mut self, reply: &str, ui: &mut dyn Interaction) {
        // The labels of its sources are for the eye.
        let reply = claims::unlabelled(reply);
        // Otherwise all of it was said.
        if self.place(&format!("{reply}\n")) {
            aloud(reply.get(self.spoken.len()..).unwrap_or_default(), ui);
        }
        self.spoken = reply;
    }

    /// The words of the answer so far. None if there will be none.
    fn words(&self, checks: &Checks<'_>) -> Option<String> {
        let text = match self.answer.source {
            Source::Unknown => return Some(String::new()),
            Source::Text => joined(checks.earlier, &self.answer.text),
            Source::Reply if checks.replies => {
                joined(checks.earlier, &partial_reply(&self.answer.text)?)
            }
            Source::Reply => return None,
        };
        let text = clean(&text);
        let mut words = claims::growing(&text);
        // With the space that ends a sentence.
        let whole = text.trim_end();
        if !words.is_empty() && whole.ends_with(&words) {
            words.push_str(&text[whole.len()..]);
        }
        Some(claims::unlabelled(&words))
    }

    fn say_ready(&mut self, checks: &Checks<'_>, ui: &mut dyn Interaction) {
        let Some(words) = self.words(checks) else {
            self.answer.held = true;
            return;
        };
        if !self.answer.begun && !words.is_empty() && !words.starts_with('<') {
            self.answer.begun = true;
            ui.emit(json!({"type":"answering"}));
        }
        let limit = MOST + checks.earlier.chars().count();
        // Each look reads all of it, so there are no more of them past the limit.
        self.answer.waits =
            words.chars().count() > limit || self.answer.text.chars().count() > 4 * MOST;
        if self.spoken.is_empty() && may_lead(&words) {
            return;
        }
        let words = without_lead(&words);
        if !self.place(&words) {
            return;
        }
        let mut written = self.spoken.len();
        while let Some(end) = sentences::sentence_end(&words, written) {
            written = end;
        }
        while let Some(end) = self.next_end(&words, checks.guard) {
            let (so_far, piece) = (&words[..end], &words[self.spoken.len()..end]);
            // Lines of a song can come back. A model that loops writes nothing else after them.
            if sentences::looped_at(so_far).is_some()
                && sentences::looped_at(&words[..written]).is_some()
            {
                break;
            }
            if so_far.chars().count() > limit
                || !checks.guard.speakable(so_far)
                || is_offer(piece)
                || checks
                    .guesses
                    .is_some_and(|asked| guessed(piece, asked).is_some())
                || checks.unlooked.note(piece).is_some()
            {
                self.answer.waits = true;
                return;
            }
            self.answer.claimed |= checks.guard.claims(piece);
            aloud(piece, ui);
            self.spoken = so_far.to_owned();
        }
    }

    /// Where the next piece to say ends: a sentence, or the first clause of a long first one,
    /// unless that tells of a deed.
    fn next_end(&self, words: &str, guard: &claims::Guard) -> Option<usize> {
        sentences::sentence_end(words, self.spoken.len()).or_else(|| {
            let first = self.spoken.is_empty().then_some(words)?;
            sentences::first_clause_end(first, 0).filter(|&end| !guard.claims(&words[..end]))
        })
    }

    /// Find where the answer goes on from what was said already. False while it only repeats that.
    fn place(&mut self, words: &str) -> bool {
        if !words.starts_with(&self.spoken) {
            if self.spoken.starts_with(words) {
                return false;
            }
            self.set_aside();
            self.answer.placed = false;
        }
        while !self.answer.placed {
            let from = self.spoken.len();
            let mut furthest = from;
            for heard in &self.heard {
                let (shared, whole) = shared(&words[from..], heard);
                let mut at = from + shared;
                if !whole {
                    if at == words.len() {
                        return false;
                    }
                    // They part here. The whole sentences they share were said.
                    let mut said = from;
                    while let Some(end) =
                        sentences::sentence_end(words, said).filter(|&end| end <= at)
                    {
                        said = end;
                    }
                    at = said;
                }
                furthest = furthest.max(at);
            }
            self.answer.placed = furthest == from;
            self.spoken = words[..furthest].to_owned();
        }
        true
    }
}

fn aloud(piece: &str, ui: &mut dyn Interaction) {
    if !piece.trim().is_empty() {
        ui.emit(json!({"type":"say","text":piece.trim()}));
    }
}

/// How far `words` begin like `heard`, whatever the spaces, and whether they hold all of it.
fn shared(words: &str, heard: &str) -> (usize, bool) {
    let mut heard = heard.chars().filter(|c| !c.is_whitespace()).peekable();
    for (at, c) in words.char_indices() {
        if heard.peek().is_none() {
            return (at, true);
        }
        if !c.is_whitespace() && heard.next() != Some(c) {
            return (at, false);
        }
    }
    (words.len(), heard.peek().is_none())
}

/// The `reply` in the arguments of a `no_action` call as far as they are written. Empty while it
/// may still come, and None once it cannot, so the words are only known when the call is whole.
pub(super) fn partial_reply(arguments: &str) -> Option<String> {
    static START: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
        regex::Regex::new(r#"\A\s*\{\s*"reply"\s*:\s*""#).expect("fixed pattern")
    });
    let Some(start) = START.find(arguments) else {
        let squeezed: String = arguments.split_whitespace().collect();
        return r#"{"reply":""#.starts_with(&squeezed).then(String::new);
    };
    let body = &arguments[start.end()..];
    let bytes = body.as_bytes();
    let mut at = 0;
    while at < bytes.len() && bytes[at] != b'"' {
        let mut width = 1;
        if bytes[at] == b'\\' {
            width = match bytes.get(at + 1) {
                Some(b'u') => {
                    // The first half of a pair waits for the second.
                    let code = body.get(at + 2..at + 6).unwrap_or_default();
                    let code = u16::from_str_radix(code, 16).unwrap_or_default();
                    if (0xD800..0xDC00).contains(&code) {
                        12
                    } else {
                        6
                    }
                }
                _ => 2,
            };
        }
        if at + width > bytes.len() {
            break;
        }
        at += width;
    }
    serde_json::from_str(&format!("\"{}\"", body.get(..at)?)).ok()
}
