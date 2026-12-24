//! What one request did so far, and what decides how it goes on.

use std::{
    collections::HashSet,
    sync::Arc,
    time::{Duration, Instant},
};

use jarvis_gate::{Args, Request};
use serde_json::Value;

use crate::{
    call::PC_AUDIO,
    limits::{Limits, Thinking},
    tool::{Done, Given, Moment, Once},
};

/// Look-ups that a remembered request tells of, and how long an argument told there may be.
const MOST_LOOKED: usize = 6;
const LONGEST_ASKED: usize = 160;
/// Where the text of a picture comes from.
pub(crate) const PICTURE: &str = "picture";
/// The arguments of a call that are the agent's own.
const AGENTS_OWN: [&str; 2] = ["progress", "depth"];

/// What the conversation before a request remembers of calls.
#[derive(Clone, Debug, Default)]
pub struct Remembered {
    /// The digests of those whose results it has.
    pub calls: HashSet<String>,
    /// The words of them and of their results, but not of searches in other conversations.
    pub words: HashSet<String>,
}

/// A request while it runs.
#[expect(
    clippy::struct_excessive_bools,
    reason = "each says something of its own"
)]
pub struct Turn {
    pub started: Instant,
    pub limit: Duration,
    /// How much of `limit` was lent to say how a call went.
    lent: Duration,
    pub request: Arc<Request>,
    /// Where the first outside text in it came from.
    pub outside: String,
    /// What was said in PC audio when it began so.
    pub heard: Arc<str>,
    pub given: Arc<Given>,
    /// Results that the model reads next. Their numbers count from its next message on.
    pub unread: Vec<Arc<str>>,
    pub once: Arc<Once>,
    pub remembered: Remembered,
    /// Those of `remembered` that the model was pointed to.
    pub reminded: HashSet<String>,
    pub thinking: Option<Thinking>,
    /// It may look up more, and takes longer for it.
    pub is_thorough: bool,
    /// The groups of tools that the model was offered last.
    pub offered: HashSet<String>,
    /// The user's own words name the tool, so its group need not be asked for (`shortcuts.rs`).
    pub is_plain: bool,
    /// The tool of a call that runs on its start, as the rest of it was cut.
    pub cut: String,
    /// Messages of the model with calls, and how many the last one has.
    pub message: u64,
    pub beside: usize,
    pub calls: u64,
    /// How often the model answered.
    pub answers: u64,
    /// The digests of the calls that were made, and those that may be made once more only.
    pub seen: HashSet<String>,
    pub unbound: HashSet<String>,
    /// The calls that brought something, and the answers in a row that brought nothing new.
    pub made: HashSet<String>,
    pub idle: u64,
    pub is_stalled: bool,
    /// Every call with how it ended.
    pub actions: Vec<String>,
    /// What was looked up, the newest few.
    pub looked: Vec<String>,
    pub lookups: u64,
    /// A call that changes something was tried.
    pub has_tried: bool,
    pub has_succeeded: bool,
    pub is_uncertain: bool,
    /// A call that changes something did not go well, whatever came after it.
    pub is_spoiled: bool,
    /// What the actions say that they did.
    pub done: Vec<String>,
    pub won: HashSet<String>,
    pub lost: Vec<String>,
    /// Pictures that the model is shown next, by name.
    pub looks: Vec<String>,
    /// How many tokens the last question was thought to have.
    pub estimate: u64,
    /// Of each question what the server counted, and what it was thought to have.
    pub counted: Vec<(u64, u64)>,
    pub has_answered: bool,
    pub has_written: bool,
    /// When the model was asked last, and how many parts of a longer piece were heard since the first.
    pub asked: Instant,
    pub parts: u64,
    /// The front has heard all of the reply.
    pub is_said: bool,
    pub is_stopped: bool,
    pub has_failed: bool,
    pub thought: String,
    /// How fast the model wrote last, in tokens a second. 0 where nobody looked.
    pub rate: f64,
    /// Calls of the request before it went on in another mode, and whether one was to change something.
    pub earlier: Vec<String>,
    pub had_tried: bool,
    /// The groups of tools that it asked for, or that the conversation used before.
    pub loaded: Vec<String>,
    /// The tools whose first note the conversation has had.
    pub introduced: HashSet<String>,
    /// The conversation is to be forgotten once the request is over.
    pub forgets: bool,
    /// Words that the user added while it ran.
    pub added: Vec<String>,
    /// All that was heard in PC audio when it began so, and what of it came later, as it is remembered.
    pub overheard: Vec<String>,
    /// What the same call said and was answered before this request, which the model reads, too.
    pub said_before: Vec<String>,
    pub joined: Vec<String>,
    /// The messages after the words of the request, as the model read them last.
    pub work: Vec<Value>,
}

impl Turn {
    /// One that begins now, for `request`, with the limits of its mode.
    pub fn new(request: Request, limits: &Limits, remembered: Remembered) -> Self {
        let words = request.words.iter().map(|words| (**words).into());
        Self {
            started: Instant::now(),
            limit: Duration::from_secs_f64(limits.max_seconds),
            lent: Duration::ZERO,
            given: Arc::new(Given {
                words: words.collect(),
                ..Given::default()
            }),
            request: Arc::new(request),
            outside: String::new(),
            heard: "".into(),
            unread: Vec::new(),
            once: Arc::default(),
            remembered,
            reminded: HashSet::new(),
            thinking: limits.thinking.clone(),
            is_thorough: false,
            offered: HashSet::new(),
            is_plain: false,
            cut: String::new(),
            message: 0,
            beside: 1,
            calls: 0,
            answers: 0,
            seen: HashSet::new(),
            unbound: HashSet::new(),
            made: HashSet::new(),
            idle: 0,
            is_stalled: false,
            actions: Vec::new(),
            looked: Vec::new(),
            lookups: 0,
            has_tried: false,
            has_succeeded: false,
            is_uncertain: false,
            is_spoiled: false,
            done: Vec::new(),
            won: HashSet::new(),
            lost: Vec::new(),
            looks: Vec::new(),
            estimate: 0,
            counted: Vec::new(),
            has_answered: false,
            has_written: false,
            asked: Instant::now(),
            parts: 0,
            is_said: false,
            is_stopped: false,
            has_failed: false,
            thought: String::new(),
            rate: 0.0,
            earlier: Vec::new(),
            had_tried: false,
            loaded: Vec::new(),
            introduced: HashSet::new(),
            forgets: false,
            added: Vec::new(),
            overheard: Vec::new(),
            said_before: Vec::new(),
            joined: Vec::new(),
            work: Vec::new(),
        }
    }

    /// Goes on from what a request was before it changed its mode. What it read stays read, and the new
    /// model starts its calls afresh.
    pub fn go_on_from(&mut self, before: Self) {
        self.request = before.request;
        self.outside = before.outside;
        self.looked = before.looked;
        self.earlier = before.earlier;
        self.earlier.extend(before.actions);
        self.had_tried = before.had_tried || before.has_tried;
        self.introduced = before.introduced;
        self.forgets = before.forgets;
        self.added = before.added;
        self.overheard = before.overheard;
        self.joined = before.joined;
        // What it refused once, and what somebody gave it, counts for its messages to come.
        (self.once, self.message, self.beside) = (before.once, before.message, before.beside);
        let mut given = before.given;
        Arc::make_mut(&mut given)
            .remembered
            .clone_from(&self.given.remembered);
        self.given = given;
    }

    /// Notes words that the user added while it ran. The model may act on them, and look things up for them.
    pub fn adds(&mut self, words: &str) {
        self.request().added(words.into());
        Arc::make_mut(&mut self.given).words.push(words.into());
        self.added.push(words.into());
        self.begins_anew();
    }

    /// Notes words that were heard in PC audio while it ran, with the line that they are remembered as. They
    /// are none of the user's.
    pub fn overhears(&mut self, words: &str, line: String) {
        self.overheard.push(words.into());
        self.joined.push(line);
        self.begins_anew();
    }

    /// The model may look things up for new words.
    fn begins_anew(&mut self) {
        (self.lookups, self.idle, self.is_stalled) = (0, 0, false);
    }

    /// Makes a request that was heard in PC audio the user's, as they spoke over it. What was heard stays
    /// text from outside. With `overlap` their words may have been PC audio's, too, and the gate goes by
    /// that.
    pub fn is_taken_over(&mut self, overlap: bool) {
        let heard: Vec<_> = self.said_before.iter().chain(&self.overheard).collect();
        let heard = heard.into_iter().map(String::as_str).collect::<Vec<_>>();
        let heard = heard.join("\n");
        self.request().take_over(heard, overlap);
        if self.outside.is_empty() {
            self.outside = PC_AUDIO.into();
        }
    }

    /// Gives it back the time in which the user listened, and more for the words said over the answer.
    pub fn goes_on(&mut self, listened: Duration, limits: &Limits) {
        let more = self.started.elapsed() + Duration::from_secs_f64(limits.max_seconds);
        self.limit = (self.limit + listened).max(more);
        self.lent = self.lent.min(self.limit - more); // the time for the new words is its own
    }

    /// Lets it answer for so many seconds at least, and returns how many come on top for that. Its time goes
    /// on meanwhile: once that is over, nothing more is lent, so that quick calls end with it, too.
    pub(crate) fn lends(&mut self, least: f64) -> Option<f64> {
        let left = self.left();
        let wants = least - left;
        if left <= self.lent.as_secs_f64() || wants <= 0.0 {
            return None;
        }
        let more = Duration::from_secs_f64(wants);
        self.limit += more;
        self.lent += more;
        Some(wants)
    }

    /// The request, to note something in it. Calls that run keep it as it was.
    pub fn request(&mut self) -> &mut Request {
        Arc::make_mut(&mut self.request)
    }

    /// The seconds until its time is over, below nothing when it is.
    pub fn left(&self) -> f64 {
        self.limit.as_secs_f64() - self.started.elapsed().as_secs_f64()
    }

    /// As a call of it finds it now.
    pub fn moment(&self, is_contained: bool) -> Moment {
        Moment {
            request: self.request.clone(),
            is_contained,
            heard: self.heard.clone(),
            message: self.message,
            beside: self.beside,
            has_acted: self.had_tried || self.has_tried,
            until: self.started + self.limit,
            given: self.given.clone(),
            once: self.once.clone(),
        }
    }

    /// Notes that the model wrote a message with that many calls, after it read all results.
    pub fn next_message(&mut self, calls: usize) {
        self.message += 1;
        self.beside = calls;
        let read = std::mem::take(&mut self.unread);
        if !read.is_empty() {
            Arc::make_mut(&mut self.given).results.extend(read);
        }
    }

    /// Lets a call that was refused before it ran be made again: once, or always after a nudge.
    pub fn unbind(&mut self, digest: &str, is_nudge: bool) {
        if is_nudge || self.unbound.insert(digest.into()) {
            self.seen.remove(digest);
        }
    }

    /// Counts what a call did, which `changes` something or only looks something up.
    pub fn count(&mut self, name: &str, args: &Args, changes: bool, done: &Done) {
        self.actions.push(format!("{name} -> {}", outcome(done)));
        if changes {
            self.has_tried = true;
            self.is_uncertain |= done.is_uncertain;
            self.is_spoiled |= !done.is_ok;
            if done.is_ok || done.has_acted {
                self.has_succeeded = true;
                self.won.insert(name.into());
                if !done.spoken.is_empty() {
                    self.done.push(done.spoken.clone());
                }
            } else if !self.lost.iter().any(|lost| lost == name) {
                self.lost.push(name.into());
            }
        } else if done.is_ok {
            self.lookups += u64::from(done.origin == "web");
            let asked = asked(args);
            if !asked.is_empty() {
                self.looked.push(format!("{name} {asked}"));
                let over = self.looked.len().saturating_sub(MOST_LOOKED);
                self.looked.drain(..over);
            }
        }
    }
}

/// How a call ended, for the note of what a request did.
fn outcome(done: &Done) -> &'static str {
    match done {
        Done { is_ok: true, .. } => "ok",
        Done {
            is_uncertain: true, ..
        } => "uncertain",
        Done {
            has_acted: true, ..
        } => "done, not cleanly",
        _ => "not done",
    }
}

/// What a look-up asked for: its words, without those that are too long.
fn asked(args: &Args) -> String {
    let own = |name: &str| AGENTS_OWN.contains(&name);
    let words = args.iter().filter(|(name, _)| !own(name));
    let words = words.filter_map(|(_, value)| value.as_str());
    let words = words.filter(|it| (1..=LONGEST_ASKED).contains(&it.chars().count()));
    words.collect::<Vec<_>>().join(", ")
}

/// Letters that two forms of a word share at the least.
const STEM: usize = 4;

/// The words of a text as they are compared.
pub fn words_of(text: &str) -> HashSet<String> {
    let lower = text.to_lowercase();
    let words = lower.split(|c: char| !(c.is_alphanumeric() || c == '_'));
    let words = words.filter(|word| !word.is_empty());
    words.map(str::to_owned).collect()
}

fn is_same(wanted: &str, kept: &str) -> bool {
    let both = wanted.chars().zip(kept.chars());
    let shared = both.take_while(|(a, b)| a == b).count();
    let shortest = wanted.chars().count().min(kept.chars().count());
    wanted == kept || shared >= STEM.max(shortest.saturating_sub(2))
}

/// Whether every word of `wanted` is among those `kept`, in some form. Never for none.
pub fn found_above(wanted: &str, kept: &HashSet<String>) -> bool {
    let wanted = words_of(wanted);
    let is_kept = |word: &String| kept.contains(word) || kept.iter().any(|one| is_same(word, one));
    !wanted.is_empty() && wanted.iter().all(is_kept)
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;
    use crate::limits::tests::limits;

    /// After an action the model gets a while to say how it went. It gets that once its time is nearly over,
    /// but no second time for what it does then.
    #[test]
    fn a_request_is_lent_time_only_while_it_has_some_of_its_own() {
        let limits = limits(&json!({"max_seconds": 2.0}));
        let mut turn = Turn::new(Request::default(), &limits, Remembered::default());
        let lent = turn.lends(15.0).unwrap();
        assert!((13.0..13.5).contains(&lent), "{lent}");
        assert!(turn.lends(1.0).is_none(), "there is enough");
        // A second later there is still some of its own, and two seconds after that there is none.
        turn.started -= Duration::from_secs(1);
        let lent = turn.lends(15.0).unwrap();
        assert!((1.0..1.5).contains(&lent), "{lent}");
        turn.started -= Duration::from_secs(2);
        assert!(turn.left() > 10.0 && turn.lends(15.0).is_none());
        // Words over the answer begin its time anew.
        turn.started -= Duration::from_secs(12);
        turn.goes_on(Duration::ZERO, &limits);
        assert!(turn.lends(15.0).is_some());
        // So do those that come while there is still much of what was lent.
        turn.started -= Duration::from_secs(5);
        assert!(turn.lends(15.0).is_none());
        turn.goes_on(Duration::ZERO, &limits);
        assert!(turn.lends(15.0).is_some());
    }
}
