//! What was looked at and tried in the preview of a request, and what each showed.

use jarvis_agent::{observed::Observed, tool::Done};
use jarvis_engine::inert;
use jarvis_gate::Args;
use serde_json::{Value, json};

use super::{ACTS, PREVIEWS, Record, SHOWS, word};

pub const MOST: usize = 32;
/// The arguments that make one thing tried another.
const TELLING: [&str; 13] = [
    "path", "element", "text", "submit", "goes_to", "action", "key", "dx", "dy", "width", "height",
    "role", "name",
];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum State {
    Verified,
    Failed,
    Blocked,
    Unverified,
}

/// One look or measurement.
#[derive(Debug)]
pub struct Check {
    number: u64,
    tool: &'static str,
    pub expected: String,
    pub state: State,
    /// The state of the previewed folder.
    stamp: String,
    pub build: String,
    /// What was tried, to tell when the same is tried again.
    case: Value,
}

impl Check {
    pub fn is_of(&self, tool: &str) -> bool {
        self.tool == tool
    }
}

/// The path of an address, without its site: a preview gets another port each time.
fn on_site(address: &str) -> &str {
    address.splitn(4, '/').last().unwrap_or_default()
}

/// What of a check has to be the same for a later one to take its place.
fn case(tool: &str, args: &Args, page: &str, expected: &str, seen: Option<&Observed>) -> Value {
    let has_start = seen.is_some_and(|seen| {
        !seen.initial.is_empty() && seen.viewport.0 != 0 && seen.viewport.1 != 0
    });
    // The same action on a repaired page counts only from a known state in a known window. Without them
    // it must be the same build.
    let build = match tool {
        PREVIEWS => "",
        ACTS if has_start => "",
        _ => seen.map_or("", |seen| &seen.build),
    };
    let is_page = tool == PREVIEWS;
    let initial = seen.filter(|_| !is_page && expected != "fits");
    let told = TELLING
        .iter()
        .filter_map(|name| Some((*name, args.get(*name)?)));
    json!([
        tool,
        expected,
        build,
        initial.map_or("", |seen| &seen.initial),
        if tool == ACTS { page } else { "" },
        on_site(word(args, "page")),
        seen.filter(|_| !is_page).map(|seen| seen.viewport),
        told.collect::<Vec<_>>(),
    ])
}

impl Record {
    /// Notes a check, and gives its number.
    pub(super) fn checked(
        &mut self,
        tool: &str,
        args: &Args,
        done: Option<&Done>,
        state: State,
    ) -> u64 {
        self.sequence += 1;
        self.is_active = true;
        self.revision = self.stamp();
        let seen = done.and_then(|done| done.observed.as_deref());
        let (tool, kind) = match tool {
            PREVIEWS => (PREVIEWS, "page"),
            ACTS => (ACTS, "interaction"),
            _ => (SHOWS, "capture"),
        };
        let expected = Some(word(args, "expect")).filter(|expect| !expect.is_empty());
        let expected = expected.unwrap_or(kind).to_owned();
        let check = Check {
            number: self.sequence,
            tool,
            case: case(tool, args, &self.preview.path, &expected, seen),
            expected,
            state,
            stamp: self.preview.stamp.clone(),
            build: seen.map(|seen| seen.build.clone()).unwrap_or_default(),
        };
        if self.checks.len() >= MOST {
            let is_done =
                |check: &Check| matches!(check.state, State::Verified | State::Unverified);
            let oldest = self.checks.iter().position(is_done).unwrap_or_default();
            if !is_done(&self.checks.remove(oldest)) {
                self.is_unresolved = true;
                self.has_dropped_checks = true;
            }
        }
        self.checks.push(check);
        self.sequence
    }

    /// Takes that the model read `read` of what the check `number` brought. Only a whole result of the page
    /// as it is now verifies something, and it then stands for what failed before in the same way.
    pub fn delivered(&mut self, number: u64, done: &Done, read: &str) {
        let Some(at) = self.checks.iter().position(|check| check.number == number) else {
            return;
        };
        let check = &self.checks[at];
        let Some(seen) = done.observed.as_deref() else {
            return;
        };
        let shows =
            check.is_of(PREVIEWS) || (!seen.check.is_empty() && seen.check == check.expected);
        if !done.is_ok
            || done.is_truncated
            || check.stamp.is_empty()
            || !has_reached(done, read)
            || seen.build.is_empty()
            || seen.build != self.preview.build
            || check.stamp != self.preview.stamp
            || !shows
        {
            return;
        }
        self.checks[at].state = State::Verified;
        if self.checks[at].is_of(ACTS) && seen.initial.is_empty() {
            return; // nobody knows what it began from
        }
        let case = self.checks[at].case.clone();
        self.checks.retain(|check| {
            check.number == number || check.case != case || check.state == State::Verified
        });
    }
}

/// Whether the model got all of a result: never when only its start was in what it read.
fn has_reached(done: &Done, read: &str) -> bool {
    let whole = inert(&done.text);
    let marked = format!("<data origin=\"{}\">{whole}</data>", done.origin);
    read == whole || read.starts_with(&marked)
}
