//! The programs of the user that somebody means by a name, each with the number it is stopped by.

use std::{
    cmp::Reverse,
    collections::{BTreeMap, BTreeSet, HashMap, HashSet},
};

use jarvis_tools_desktop::text::strip;
use serde::{Deserialize, Serialize};

use crate::{
    Place, age,
    facts::{FACTS, say},
    names::{is_named, printable, spoken},
    protected::Protection,
    table::{Process, Table},
    windows::{self, Window},
};

#[derive(Deserialize)]
pub struct Asked {
    name: String,
}

#[derive(Serialize)]
pub struct Found {
    text: String,
    note: String,
    shown: Vec<Shown>,
}

/// A process in the list, for the call that stops it.
#[derive(Serialize)]
struct Shown {
    pid: u32,
    program: String,
    started: u64,
    /// The title it was found by, when nothing else of it has the name.
    title: String,
    row: String,
}

struct Match<'a> {
    process: &'a Process,
    program: String,
    window: Option<&'a Window>,
    by_name: bool,
    /// How many other matches it started.
    below: usize,
}

/// What can be stopped of what has the `spoken` name, the newest first, and what never is.
struct Matches<'a> {
    found: Vec<Match<'a>>,
    protected: Vec<String>,
}

/// The reason when the name is none.
pub fn find(asked: &Asked, place: &Place) -> Result<Found, String> {
    let limits = &FACTS.limits;
    let spoken = spoken(&asked.name);
    if spoken.concat().chars().count() < limits.spoken_least {
        return Err(say("find", "no_name", &[]));
    }
    let table = Table::read_in_time(&place.processes);
    // Titles are an extra: without them the names stay.
    let windows = windows::read(place.socket.as_deref()).unwrap_or_default();
    let Matches { found, protected } = matches(&spoken, &table, &windows, place);
    let shown: Vec<_> = found
        .iter()
        .take(limits.shown)
        .map(|one| Shown {
            pid: one.process.pid,
            program: one.program.clone(),
            started: one.process.started,
            title: one
                .window
                .filter(|_| !one.by_name)
                .map_or_else(String::new, |window| printable(&window.title, limits.title)),
            row: row(one, place),
        })
        .collect();
    let named = [("name", asked.name.as_str())];
    let (mut lines, mut steps) = (Vec::new(), Vec::new());
    if !found.is_empty() {
        lines.push(say("find", "heading", &named));
        lines.extend(shown.iter().map(|one| one.row.clone()));
        if found.len() > shown.len() {
            let more = (found.len() - shown.len()).to_string();
            lines.push(say("find", "more", &[("count", &more)]));
            steps.push(say("step", "exact", &[]));
        }
        steps.push(say("step", "one", &[]));
        if shown.len() > 1 {
            steps.push(say("step", "which", &[]));
        }
    } else if !protected.is_empty() {
        lines.push(say("find", "only_protected", &named));
        steps.push(say("step", "why", &[]));
    } else {
        lines.push(say("find", "none", &named));
        // A misheard name may be that of a program with a window.
        let open = open(&windows);
        if open.is_empty() {
            steps.push(say("step", "tell", &[]));
        } else {
            lines.push(say("find", "open", &[("programs", &open.join(", "))]));
            steps.push(say("step", "misheard", &[]));
        }
    }
    if !protected.is_empty() {
        let programs = protected.join("; ");
        lines.push(say("find", "protected", &[("programs", &programs)]));
    }
    Ok(Found {
        text: lines.join("\n"),
        note: steps.join(" "),
        shown,
    })
}

fn matches<'a>(
    spoken: &[String],
    table: &'a Table,
    windows: &'a [Window],
    place: &Place,
) -> Matches<'a> {
    let limits = &FACTS.limits;
    let protection = Protection::new(table, place.user, &place.own());
    let windows = windows::by_process(windows);
    let (mut found, mut protected) = (Vec::new(), BTreeSet::new());
    for process in table.iter().filter(|process| !process.has_ended()) {
        let window = windows.get(&process.pid).copied();
        let of_window =
            |text: fn(&Window) -> &str| window.is_some_and(|w| is_named(spoken, text(w)));
        let by_name = table
            .names(process)
            .iter()
            .any(|name| is_named(spoken, name))
            || of_window(|window| &window.class);
        if !by_name && !of_window(|window| &window.title) {
            continue;
        }
        if let Some(why) = protection.of(process) {
            let name = printable(&process.command, limits.program);
            protected.insert(format!("{name} ({why})"));
            continue;
        }
        found.push(Match {
            process,
            program: table.program(process),
            window,
            by_name,
            below: 0,
        });
    }
    if found.iter().any(|one| one.by_name) {
        found.retain(|one| one.by_name);
    }
    Matches {
        found: topmost(found, table),
        protected: protected.into_iter().take(limits.protected_shown).collect(),
    }
}

/// The topmost of each tree of matches, with how many are below it.
fn topmost<'a>(mut found: Vec<Match<'a>>, table: &Table) -> Vec<Match<'a>> {
    let known: HashSet<u32> = found.iter().map(|one| one.process.pid).collect();
    let mut below: HashMap<u32, usize> = HashMap::new();
    found.retain(|one| {
        let mut above = table.chain(one.process.parent);
        above.retain(|pid| known.contains(pid));
        if let Some(top) = above.last() {
            *below.entry(*top).or_default() += 1;
        }
        above.is_empty()
    });
    for one in &mut found {
        one.below = below.get(&one.process.pid).copied().unwrap_or_default();
    }
    found.sort_by_key(|one| (Reverse(one.process.started), one.process.pid));
    found
}

fn row(one: &Match<'_>, place: &Place) -> String {
    let pid = one.process.pid.to_string();
    let named = [("pid", pid.as_str()), ("program", &one.program)];
    let mut parts = vec![say("row", "process", &named)];
    parts.extend(one.window.and_then(titled));
    parts.extend(age(one.process.started, place));
    if one.below > 0 {
        let what = if one.below == 1 { "child" } else { "children" };
        parts.push(say("row", what, &[("count", &one.below.to_string())]));
    }
    if !one.by_name {
        parts.push(say("row", "by_title", &[]));
    }
    format!("- {}", parts.join(", "))
}

/// The title of a window that has one.
pub fn titled(window: &Window) -> Option<String> {
    let title = printable(&window.title, FACTS.limits.title);
    (!strip(&window.title).is_empty()).then(|| say("row", "window", &[("title", &title)]))
}

/// The programs with a window open, each with the title of its first one.
fn open(windows: &[Window]) -> Vec<String> {
    let limits = &FACTS.limits;
    let mut named = BTreeMap::new();
    for window in windows
        .iter()
        .rev()
        .filter(|window| !window.class.is_empty())
    {
        let title = printable(&window.title, limits.title);
        named.insert(printable(&window.class, limits.program), title);
    }
    let programs = named.into_iter().map(|(class, title)| {
        // Once more: the cut may have left a space at the end.
        let class = printable(&class, limits.program);
        if title.is_empty() {
            class
        } else {
            format!("{class} (\"{title}\")")
        }
    });
    programs.take(limits.shown).collect()
}
