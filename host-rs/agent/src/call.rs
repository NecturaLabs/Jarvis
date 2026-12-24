//! Requests that are not the user's own: words that the voice service heard in what the PC plays, and those
//! of a job that fell due.
//!
//! What somebody in PC audio asks has a conversation of its own. It is kept in memory alone, for a few
//! minutes, and the user's own is never given to them.

use std::{
    collections::{BTreeSet, HashSet},
    path::Path,
    time::Duration,
};

use jarvis_contracts::{Json, TEXTS};
use jarvis_gate::{Heard, Request};
use jarvis_program::words::fill;
use serde_json::{Value, json};

use crate::{
    audit::Audit,
    calls::is_private,
    conversation::{Conversation, Exchange, inert},
    notes, prompt,
    setup::Setup,
    talk::{MEMORY, Talk, now, today},
    turn::Turn,
};

/// Where words come from that were heard in what the PC plays.
pub(crate) const PC_AUDIO: &str = "pc_audio";
const WORDS: Json = TEXTS.at(PC_AUDIO);
/// A call is forgotten after so long without a request of it.
const IDLE: Duration = Duration::from_mins(5);
/// The user hears what Jarvis answers there, so their request within this time may be about it.
const JUST_BEFORE: Duration = Duration::from_mins(2);

/// Whose a request is. The front says it, by how it heard the words, and never the words themselves.
#[derive(Clone, Debug, Default)]
pub struct Whose {
    /// Heard in what the PC plays.
    pub is_foreign: bool,
    /// The user let those they hear there act for them when the words were said.
    pub is_delegated: bool,
    /// A job fell due: its words are the model's.
    pub is_scheduled: bool,
    /// Where text from outside came from that may have steered it before.
    pub steered_by: BTreeSet<String>,
}

impl Whose {
    pub(crate) fn origin(&self) -> &'static str {
        if self.is_foreign {
            PC_AUDIO
        } else {
            jarvis_records::transcript::OWN
        }
    }

    /// Whether its words are the user's own.
    fn is_own(&self) -> bool {
        !self.is_foreign && !self.is_scheduled && self.steered_by.is_empty()
    }

    /// Of the words of the request, those that are the user's own.
    pub(crate) fn own<'a>(&self, words: &'a str) -> &'a str {
        if self.is_own() { words } else { "" }
    }

    /// Notes in a request where text came from that steered it before it began.
    pub(crate) fn note(&self, request: &mut Request) {
        for origin in &self.steered_by {
            brought(request, origin, String::new());
            request.private |= is_private(origin) || origin == "memory-private";
        }
    }
}

/// Notes that text from there came into a request.
pub(crate) fn brought(request: &mut Request, origin: &str, text: String) {
    let heard = Heard {
        origin: origin.into(),
        text,
        listing: false,
        entries: Vec::new(),
        prose: String::new(),
    };
    request.saw(heard, HashSet::new());
}

/// Whose words were heard in PC audio, as the model reads it before them.
pub(crate) fn note(setup: &Setup, is_delegated: bool) -> String {
    let how = if is_delegated {
        "from_granted"
    } else {
        "from_others"
    };
    let source = inert(&prompt::pc_source(&setup.values["audio"]));
    fill(WORDS.at(how).words(), &[("source", &source)])
}

/// Words heard in PC audio with that note, as a later request reads them.
pub(crate) fn heard(note: &str, words: &str) -> String {
    format!("{note} <heard>{}</heard>", inert(words))
}

/// The same as the engine takes them.
pub(crate) fn part(setup: &Setup, is_delegated: bool, words: &str) -> Value {
    json!({
        "text": words,
        "origin": PC_AUDIO,
        "note": note(setup, is_delegated),
        "granted": is_delegated,
    })
}

/// The conversation of those who are heard in PC audio. It is never summed up and never saved.
#[derive(Default)]
pub(crate) struct Call {
    pub conversation: Conversation,
    /// The groups of tools that its last request had.
    pub loaded: Vec<String>,
    /// When its last request ended.
    last: Duration,
}

impl Call {
    pub fn expire(&mut self, now: Duration) {
        if !self.conversation.is_empty() && now.saturating_sub(self.last) > IDLE {
            self.conversation.clear();
        }
    }

    /// Keeps a request with what was done, but not its work. The oldest go once there is no room.
    pub fn remember(&mut self, request: String, reply: String, turn: &Turn) -> String {
        let outside = if turn.outside.is_empty() && self.conversation.holds_outside_but(&[]) {
            MEMORY.into()
        } else {
            turn.outside.clone()
        };
        let kept = Exchange {
            request,
            reply,
            is_private: turn.request.private && !outside.is_empty(),
            outside,
            when: today(),
            name: Exchange::new_name(),
            ..Exchange::did(turn)
        };
        let name = kept.name.clone();
        self.conversation.turns.push(kept);
        self.conversation.drop_to_fit(false);
        self.last = now();
        name
    }
}

impl Talk {
    /// Follows the way in which Jarvis talks. In another one a call is forgotten, as the model would copy
    /// its earlier replies.
    pub(crate) fn follow_style(&mut self, setup: &Setup, state: &Path, audit: &Audit<'_>) {
        let voice = notes::voice(&setup.values["audio"]);
        let style = voice + &notes::style(&state.join("persona.json"));
        let before = self.style.replace(style);
        if before.is_some() && before != self.style && !self.call.conversation.turns.is_empty() {
            self.call.conversation.clear();
            audit.record("call_memory_cleared", json!({"reason": "style"}));
        }
    }

    /// All that the call said and was answered so far, as far as the model still reads it.
    pub(crate) fn call_so_far(&self) -> Vec<String> {
        let Conversation { summary, turns, .. } = &self.call.conversation;
        let both = turns
            .iter()
            .flat_map(|turn| [&turn.request, &turn.looked, &turn.reply].map(String::clone));
        let all = [summary.clone()].into_iter().chain(both);
        all.filter(|words| !words.is_empty()).collect()
    }

    /// What somebody in PC audio said and was answered just before a request of the user, when nothing of
    /// the user came after it. It stays words from outside, and joins this request alone.
    pub(crate) fn just_before(&self, request: &mut Request, now: Duration) -> String {
        let call = &self.call;
        let Some(turn) = call.conversation.turns.last() else {
            return String::new();
        };
        let has_turns = !self.conversation.turns.is_empty();
        let is_older = self.last.is_some_and(|last| has_turns && call.last <= last);
        if is_older || now.saturating_sub(call.last) > JUST_BEFORE {
            return String::new();
        }
        let both = format!("{}\n{}", turn.request, turn.reply);
        brought(request, PC_AUDIO, both);
        let begins = WORDS.at("just_before").words();
        let reply = inert(&turn.reply);
        format!("{begins}\n{}\n<said>{reply}</said>", turn.request)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn turn(request: &str) -> Exchange {
        Exchange {
            request: request.into(),
            reply: "Yes.".into(),
            ..Exchange::default()
        }
    }

    /// A conversation and a call whose last requests ended so long ago.
    fn talk(own: Duration, heard: Duration) -> Talk {
        let mut talk = Talk::new(900.0);
        talk.conversation.turns.push(turn("Mine."));
        talk.last = Some(NOW - own);
        talk.call.conversation.turns.push(turn("Theirs."));
        talk.call.last = NOW - heard;
        talk
    }

    const NOW: Duration = Duration::from_hours(24);
    const SLACK: Duration = Duration::from_secs(1);

    #[test]
    fn a_silence_ends_the_call_and_the_conversation_each_after_its_own_time() {
        let idle = Duration::from_mins(15);
        for (own, heard, is_kept, is_known) in [
            (idle - SLACK, IDLE - SLACK, true, true),
            (idle - SLACK, IDLE + SLACK, true, false),
            (idle + SLACK, IDLE - SLACK, false, true),
        ] {
            let mut talk = talk(own, heard);
            assert_eq!(talk.expire(NOW), !is_kept);
            assert_eq!(talk.conversation.is_empty(), !is_kept);
            assert_eq!(talk.call.conversation.is_empty(), !is_known);
        }
    }

    #[test]
    fn a_request_soon_after_a_call_knows_what_was_said_there_last() {
        let hour = Duration::from_hours(1);
        for (own, heard, is_told) in [
            (hour, JUST_BEFORE - SLACK, true),
            (hour, JUST_BEFORE + SLACK, false),
            // The user went on with their own after it.
            (Duration::ZERO, JUST_BEFORE - SLACK, false),
        ] {
            let mut request = Request::default();
            let said = talk(own, heard).just_before(&mut request, NOW);
            assert_eq!(said.contains("Theirs."), is_told, "{said}");
            assert_eq!(request.outside.contains(PC_AUDIO), is_told);
        }
    }
}
