//! What the user hears of a request that ends without the model's own answer (`jarvis/agent/endings.py`,
//! and `_failed` of `usage.py`).

use std::sync::LazyLock;

use jarvis_program::words::fill;
use serde_json::{Value, json};

use crate::{audit::Audit, limits::Limits, model::NoAnswer, room, turn::Turn};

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
        return after_acting(turn, said("too_long_after"));
    }
    // What the calls brought is the most of it then, and not the user's words.
    said(if turn.actions.is_empty() {
        "too_long"
    } else {
        "too_long_work"
    })
    .into()
}

/// For a model that did not answer. No conversation came before the request, so none makes room.
pub fn failed(turn: &mut Turn, why: &NoAnswer, limits: &Limits, audit: &Audit<'_>) -> String {
    audit.record("model_error", json!({"error": why.words()}));
    turn.has_failed = true;
    let name = match why {
        NoAnswer::TooLong(Some(counted)) if *counted > room::window(limits) => {
            audit.record("request_too_long", json!({"tokens": counted}));
            return too_long(turn);
        }
        NoAnswer::TooLong(_) => {
            audit.record("memory_trimmed", json!({"turns": 0}));
            if has_acted(turn) {
                "full_after"
            } else {
                "full"
            }
        }
        NoAnswer::Off => "model_off",
        NoAnswer::Missing => "model_missing",
        NoAnswer::NoRoom => "model_no_room",
        NoAnswer::Far => "remote_model_down",
        NoAnswer::Stopped | NoAnswer::Lost => "model_down",
    };
    after_acting(turn, said(name))
}
