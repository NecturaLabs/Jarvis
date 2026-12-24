//! How a conversation is kept to its room: by leaving out work, by a summary that the model writes, or by
//! forgetting the oldest requests (`_fit_memory`, `_overflowed` and `_calibrate` of `jarvis/agent`).

use std::{sync::LazyLock, time::Duration};

use jarvis_engine::grouped;
use jarvis_model::fault::Kind;
use jarvis_program::words::fill;
use jarvis_system::scope::Stop;
use regex::Regex;
use serde_json::{Value, json};

use crate::{
    audit::Audit,
    conversation::{Conversation, said},
    limits::Limits,
    model::{Model, Patience},
    room::window,
    talk::Talk,
    tool::audited,
    turn::Turn,
};

/// The least and the most tokens that the server may count for each one here, and the change that counts.
const RATIOS: (f64, f64) = (0.65, 4.0);
const STEP: f64 = 0.01;
/// On top of a count that is below the estimate.
const CUSHION: f64 = 1.05;
/// The tokens of a summary, and the words that it is asked for.
const SUMMARY: u64 = 700;
const WORDS: u64 = SUMMARY * 3 / 5;
/// Characters of a summary that says something, and of a text so short that less can stand for it.
const SAYS: usize = 30;
const SHORT: usize = 6000;

/// Who answers, and what is told of it.
pub(crate) struct Fits<'a> {
    pub model: &'a dyn Model,
    pub limits: &'a Limits,
    pub audit: &'a Audit<'a>,
    pub stop: &'a Stop,
}

/// Learns from the server's count of a question how dense its text is.
fn learn(ratio: f64, counted: u64, estimate: u64) -> f64 {
    if estimate == 0 {
        return ratio;
    }
    let seen = counted as f64 / estimate as f64;
    let wanted = if seen < 1.0 {
        (seen * CUSHION).min(1.0)
    } else {
        seen
    };
    let wanted = wanted.clamp(RATIOS.0, RATIOS.1);
    if (wanted - ratio).abs() < STEP {
        ratio
    } else {
        wanted
    }
}

impl Talk {
    /// Learns from all questions of a request.
    pub(crate) fn learns(&mut self, turn: &Turn) {
        for (counted, estimate) in &turn.counted {
            self.ratio = learn(self.ratio, *counted, *estimate);
        }
    }

    /// Puts a summary that the engine wrote in the middle of a request in the place of what it stands for.
    /// `seen` is what the engine was given.
    pub(crate) fn folded(&mut self, chat: &Value, seen: &Conversation) {
        let upto = chat["summary_upto"].as_u64().unwrap_or_default() as usize;
        let summary = chat["summary"].as_str().unwrap_or_default();
        if upto == 0 || summary.is_empty() {
            return;
        }
        // The engine had the newest ones.
        let before = self.conversation.turns.len() - seen.turns.len();
        let count = before + upto.min(seen.turns.len());
        self.conversation.fold(count, summary);
    }

    /// Makes room after the server found a request too long. The oldest of the conversation that it was
    /// given goes until it fits. False when it would not fit without any conversation, and then nothing goes.
    pub(crate) fn overflowed(
        &mut self,
        turn: &Turn,
        counted: Option<u64>,
        seen: &Conversation,
        is_call: bool,
        (limits, audit): (&Limits, &Audit<'_>),
    ) -> bool {
        if let Some(counted) = counted {
            self.ratio = learn(self.ratio, counted, turn.estimate);
        }
        self.makes_room(limits);
        if let Some(counted) = counted.filter(|_| turn.estimate > 0) {
            let room = window(limits);
            // Of what the server counted, the request has its share.
            let own = turn.estimate as f64 - seen.cost() as f64;
            if counted as f64 * own / turn.estimate as f64 > room as f64 {
                self.makes_room(limits);
                audit.record("request_too_long", json!({"tokens": counted}));
                return false;
            }
            let over = ((counted as f64 - room as f64) / self.ratio).max(0.0) as u64;
            let given = self.given(is_call);
            given.budget = given.budget.min(given.cost().saturating_sub(over));
        }
        let dropped = self.given(is_call).drop_to_fit(false);
        self.makes_room(limits);
        audit.record("memory_trimmed", json!({"turns": dropped}));
        true
    }
}

/// `one` or `many` of what was done with the oldest requests.
fn counted(name: &str, count: usize) -> String {
    if count == 1 {
        return said(&format!("{name}_one")).into();
    }
    fill(said(name), &[("count", &count.to_string())])
}

/// The words up to the end of the last whole sentence.
fn whole_sentences(words: &str) -> &str {
    static ENDS: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"[.!?](?:\s|\z)").expect("a pattern"));
    let last = ENDS.find_iter(words).last();
    last.map_or("", |last| words[..=last.start()].trim())
}

impl Fits<'_> {
    /// Keeps the conversation to its room after a request, and returns what the user is told of that. When
    /// they stop it meanwhile, all stays as it is, and the next request reads what fits.
    pub(crate) fn fit(&self, talk: &mut Talk) -> Option<String> {
        talk.makes_room(self.limits);
        let all = &mut talk.conversation;
        if !all.is_over() || self.stop.is_set() {
            return None;
        }
        let before = all.cost();
        let mut done = Vec::new();
        let shed = all.shed_work(all.shed_to());
        if shed > 0 {
            let line = json!({"turns": shed, "tokens": all.cost()});
            self.audit.record("memory_work_shed", line);
            done.push(counted("shed", shed));
        }
        if all.is_over() && self.sums_up(all) {
            done.push(said("summarized").into());
        }
        if all.is_over() && !self.stop.is_set() {
            let had_summary = !all.summary.is_empty();
            let dropped = all.drop_to_fit(true);
            self.audit
                .record("memory_trimmed", json!({"turns": dropped}));
            if dropped > 0 {
                done.push(counted("dropped", dropped));
            }
            if had_summary && all.summary.is_empty() {
                done.push(said("summary_dropped").into());
            }
        }
        let after = all.cost();
        if after >= before || done.is_empty() {
            return None;
        }
        let (before, after) = (grouped(before), grouped(after));
        let done = done.join(" and ");
        let with = [("done", &*done), ("before", &before), ("after", &after)];
        Some(fill(said("condensed"), &with))
    }

    /// Has the model write a summary of the oldest requests. False when there is none.
    fn sums_up(&self, all: &mut Conversation) -> bool {
        let count = all.to_fold();
        if count == 0 {
            return false;
        }
        self.audit
            .record("memory_summarizing", json!({"turns": count}));
        let Some(summary) = self.summary(all, count) else {
            return false;
        };
        all.fold(count, &summary);
        let line = json!({"turns": count, "tokens": all.cost()});
        self.audit.record("memory_summarized", line);
        true
    }

    fn summary(&self, all: &Conversation, count: usize) -> Option<String> {
        let text = |message: &Value| message["content"].as_str().unwrap_or_default().to_owned();
        let before = all.summed_up().first().map(text);
        let turns = all.turns[..count].iter().map(|turn| {
            let bare = turn.bare();
            format!("Owner: {}\nAssistant: {}", text(&bare[0]), text(&bare[1]))
        });
        let source = before.into_iter().chain(turns).collect::<Vec<_>>();
        let source = source.join("\n\n");
        let asks = fill(said("summarize"), &[("words", &WORDS.to_string())]);
        let body = json!({
            "messages": [
                {"role": "system", "content": asks},
                {"role": "user", "content": format!("{source}{}", said("summarize_now"))},
            ],
            "max_tokens": SUMMARY,
        });
        let patience = Patience {
            answer: Duration::from_secs_f64(self.limits.max_seconds),
            load: Duration::ZERO,
        };
        let answer = match self.model.ask(&body, patience, self.stop, None) {
            Ok(answer) => answer,
            Err(why) if why.kind == Kind::Stopped => return None,
            Err(why) => {
                self.audit
                    .record("model_error", json!({"error": audited(&why.text)}));
                return None;
            }
        };
        let words = answer["content"].as_str().unwrap_or_default().trim();
        let words = if answer["finish_reason"] == "length" {
            whole_sentences(words) // the length cut what comes after
        } else {
            words
        };
        let says = words.chars().count() >= SAYS || source.chars().count() <= SHORT;
        (!words.is_empty() && says).then(|| words.into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_count_of_the_server_moves_the_estimate_only_so_far() {
        for (counted, estimate, ratio) in [
            (3_999, 1_000, 3.999),
            (4_000, 1_000, 4.0),
            (9_000, 1_000, 4.0), // a server that counts what is not there
            (u64::MAX, 1, 4.0),
            (1, 1_000, 0.65),
        ] {
            let learned = learn(1.0, counted, estimate);
            assert!((learned - ratio).abs() < 1e-9, "{counted}: {learned}");
        }
        assert!((learn(4.0, 1_000, 1_000) - 1.0).abs() < 1e-9); // and it finds its way back
    }
}
