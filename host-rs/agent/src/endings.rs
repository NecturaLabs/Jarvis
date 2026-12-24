//! What the user hears of a request that ends without the model's own answer (`jarvis/agent/endings.py`,
//! and `_failed` of `usage.py`).

use std::sync::LazyLock;

use jarvis_model::fault::{Fault, Kind, SAID as SAYS};
use jarvis_program::words::fill;
use serde_json::{Value, json};

use crate::{audit::Audit, turn::Turn};

/// The most actions that the reply of a stopped request tells of.
const MOST_TOLD: usize = 5;

static SAID: LazyLock<Value> = LazyLock::new(|| {
    let replies: Value = serde_json::from_str(jarvis_contracts::REPLIES).expect("they are JSON");
    replies["endings"].clone()
});

/// A sentence of `endings` in `contracts/replies.json`.
pub fn said(name: &str) -> &'static str {
    SAID[name].as_str().unwrap_or_default()
}

/// What is said of a model that gave no answer, by its name in `contracts/model_server.json`.
fn of_model(name: &str) -> &'static str {
    SAYS.at(name).words()
}

/// What stands in the conversation where the user stopped a request. The model never says it.
pub fn mark() -> &'static str {
    said("mark")
}

/// How a request ended, as a front is told.
pub fn outcome(turn: &Turn) -> &'static str {
    match turn {
        Turn {
            is_stopped: true, ..
        } => "stopped",
        Turn {
            has_failed: true, ..
        } => "failed",
        _ => "completed",
    }
}

/// Whether asking again would do something twice.
fn has_acted(turn: &Turn) -> bool {
    turn.has_succeeded || turn.is_uncertain
}

/// Puts what was done, or may have been, before the rest.
fn after_acting(turn: &Turn, rest: &str) -> String {
    let done = || turn.done.last().map_or(said("acted_first"), String::as_str);
    let first = turn.has_succeeded.then(done);
    let maybe = turn.is_uncertain.then(|| said("maybe_first"));
    let all: Vec<_> = first.into_iter().chain(maybe).chain([rest]).collect();
    all.join(" ")
}

pub fn out_of_time(turn: &mut Turn) -> String {
    turn.has_failed |= !turn.has_succeeded;
    let words = match turn.done.last() {
        _ if !turn.has_succeeded => said("took_too_long").to_owned(),
        Some(done) => format!("{done} {}", said("ran_out")),
        None => said("acted_then_ran_out").to_owned(),
    };
    if turn.is_uncertain {
        return format!("{words} {}", said("maybe_first"));
    }
    words
}

/// For an answer without words.
fn nothing_said(turn: &Turn) -> &'static str {
    said(match turn {
        Turn {
            is_uncertain: true, ..
        } => "maybe_done",
        Turn {
            has_tried: true,
            is_spoiled: false,
            ..
        } => "done",
        Turn {
            has_succeeded: true,
            ..
        } => "not_clean",
        _ => "no_answer",
    })
}

/// For a window that shows what a stopped request did. Nothing when it did nothing.
pub fn stopped(turn: &Turn) -> String {
    if turn.done.is_empty() {
        let has_looked = !turn.actions.is_empty() && !turn.has_tried;
        let words = if has_looked {
            said("stopped_after_looking")
        } else {
            ""
        };
        return words.into();
    }
    let earlier = turn.done.len().saturating_sub(MOST_TOLD);
    let before = if earlier > 0 {
        fill(said("done_earlier"), &[("count", &earlier.to_string())])
    } else {
        String::new()
    };
    let done = turn.done[earlier..].join(" ");
    let with = [
        ("stopped", said("stopped")),
        ("before", &*before),
        ("done", &*done),
    ];
    fill(said("done_so_far"), &with)
}

/// For an engine that got lost.
pub fn lost(turn: &mut Turn) -> String {
    turn.has_failed = true;
    let rest = said(if has_acted(turn) {
        "lost_after"
    } else {
        "lost"
    });
    after_acting(turn, rest)
}

/// For a `finish` without an answer, by its code.
pub fn without_answer(turn: &mut Turn, code: &str, audit: &Audit<'_>) -> String {
    match code {
        // The model was still writing.
        "timed_out" | "no_answer" => out_of_time(turn),
        "no_words" => nothing_said(turn).into(),
        "call_cut" => said("call_too_long").into(),
        "context_full" => {
            audit.record("request_too_long", json!({"tokens": turn.estimate}));
            too_long(turn)
        }
        _ => lost(turn),
    }
}

/// For what does not fit into the window even without a conversation.
fn too_long(turn: &mut Turn) -> String {
    turn.has_failed = true;
    if has_acted(turn) {
        return after_acting(turn, of_model("too_long_alone_after"));
    }
    // What the calls brought is the most of it then, and not the user's words.
    let is_short = turn.actions.is_empty() && turn.work.is_empty();
    of_model(if is_short {
        "too_long_alone"
    } else {
        "too_long_work"
    })
    .into()
}

/// For a model that did not answer. `overflowed` makes room when the request did not fit, by the tokens that
/// the server counted, and says whether that helps.
pub fn failed(
    turn: &mut Turn,
    why: &Fault,
    audit: &Audit<'_>,
    overflowed: impl FnOnce(&Turn, Option<u64>) -> bool,
) -> String {
    let words = crate::tool::audited(&why.text);
    audit.record("model_error", json!({"error": words}));
    turn.has_failed = true;
    let counted = match why.kind {
        Kind::TooLong(counted) => counted,
        _ => return after_acting(turn, why.said().unwrap_or(of_model("down"))),
    };
    if !overflowed(turn, counted) {
        return too_long(turn);
    }
    let has_acted = has_acted(turn);
    let name = if has_acted {
        "context_full_after"
    } else {
        "context_full"
    };
    after_acting(turn, of_model(name))
}

#[cfg(test)]
mod tests {
    use jarvis_gate::Request;

    use super::*;
    use crate::{limits::tests::limits, turn::Remembered};

    /// Nobody knows then how the rest went, but what was done is known.
    #[test]
    fn a_request_whose_engine_was_lost_says_what_it_did_first() {
        let new = || {
            Turn::new(
                Request::default(),
                &limits(&json!({})),
                Remembered::default(),
            )
        };
        let mut turn = new();
        assert_eq!(lost(&mut turn), said("lost"));
        assert!(turn.has_failed);
        let mut turn = new();
        turn.done.push("I paused it.".into());
        (turn.has_tried, turn.has_succeeded) = (true, true);
        assert_eq!(
            lost(&mut turn),
            format!("I paused it. {}", said("lost_after"))
        );
    }
}
