//! A standing instruction for later chats: kept only when the user asked for it.

use jarvis_grounding::{Side, casefold, split};
use serde_json::Value;

use super::{allow::is_something, refused};
use crate::{
    Args, Request,
    facts::{FACTS, lists},
    shown,
};

fn plain(text: &str) -> String {
    let text = casefold(text);
    let words: Vec<_> = split(Side::Host, &text).collect();
    words.join(" ")
}

/// Whether the note is in the user's words: as they wrote it, or if `may_leave_out`, all its words are theirs.
fn is_said(words: &str, args: &Args, may_leave_out: bool) -> bool {
    let note = args.get("note").map(|note| plain(&shown::text(note)));
    let note = note.unwrap_or_default();
    let note = note.trim_matches(['.', '"', ' ']);
    let words = plain(words);
    let is_theirs = |word: &str| {
        words
            .split([' ', '.', ',', ':', '"'])
            .any(|said| said == word)
    };
    !note.is_empty()
        && (words.contains(note)
            || may_leave_out && note.split([' ', '.', ',', ':', '"']).all(is_theirs))
}

/// Why a standing instruction is not kept; nothing when it is. It steers every later chat, so it is in the
/// user's own words: a page or an earlier answer may hold others. `drops` is the argument with the notes that
/// saving this one would push out.
pub fn refuses(request: &Request, args: &Args, drops: &str) -> Option<&'static str> {
    let asked = !request.foreign && !matches!(&*request.noted, "timed_out" | "closed");
    if !asked || request.scheduled {
        return Some(refused("instruction"));
    }
    let outside = |origin: &String| !lists(&FACTS.origins.remembered, origin);
    let is_alone = !request.outside.iter().any(outside);
    let removes = args.get("remove").is_some_and(is_something);
    let adds = !removes || args.get("note").is_some_and(is_something);
    if adds && !is_said(&request.owner(), args, is_alone) {
        return Some(refused("exact"));
    }
    // Where a page or a file was read, one goes only by the number the user gave.
    let number = args.get("remove").map(shown::text).unwrap_or_default();
    let names = |words: &str| {
        words
            .split(|sign: char| !sign.is_alphanumeric())
            .any(|word| word == number)
    };
    if removes && !is_alone && !names(&request.owner()) {
        return Some(refused("exact"));
    }
    let room = usize::from(removes);
    let dropped = args
        .get(drops)
        .and_then(Value::as_array)
        .map_or(0, Vec::len);
    (dropped > room).then(|| refused("full"))
}
