//! Every running program of the user, with its processes added up. It shows no process's number.

use std::{
    cmp::Reverse,
    collections::HashMap,
    path::Path,
    time::{Duration, Instant},
};

use jarvis_tools_web::text::number;
use serde::{Deserialize, Serialize};

use crate::{
    Pc, Place, age,
    facts::{FACTS, say},
    find::titled,
    protected::Protection,
    table::{Process, Table},
    windows,
};

const MEGABYTE: u64 = 1 << 20;
const GIGABYTE: u64 = 1 << 30;

#[derive(Deserialize)]
pub struct Asked {
    #[serde(default)]
    sort: Sort,
    count: Option<usize>,
}

#[derive(Clone, Copy, Default, Deserialize)]
#[serde(rename_all = "lowercase")]
enum Sort {
    #[default]
    Memory,
    Cpu,
    Newest,
}

#[derive(Serialize)]
pub struct Listed {
    text: String,
    note: String,
    shown: [u32; 0], // no number was shown, so none can be stopped
}

struct Program {
    name: String,
    processes: Vec<u32>,
    memory: u64,
    /// Ticks that its processes had a processor for while it was measured.
    used: u64,
    /// When the newest of its processes started.
    started: u64,
    /// Why one of its processes is never stopped.
    never: Option<&'static str>,
    /// Whether another of them may be.
    stoppable: bool,
}

/// What a program uses of the PC.
pub struct Use {
    pub name: String,
    /// Bytes.
    pub memory: u64,
    /// Its share of the whole processor, all threads counted.
    pub percent: f64,
}

/// To be waited for from outside: it takes as long as the slowest process.
pub fn uses(place: &Place, pc: &dyn Pc) -> Vec<Use> {
    let (programs, measured) = running(place, pc, Table::read);
    let share = share(measured, place);
    let uses = programs.into_iter().map(|one| Use {
        name: one.name,
        memory: one.memory,
        percent: one.used as f64 * share,
    });
    uses.collect()
}

/// What one tick of that time is of the whole processor, in percent.
fn share(measured: f64, place: &Place) -> f64 {
    100.0 / place.ticks / measured / place.processors
}

pub fn list(asked: &Asked, place: &Place, pc: &dyn Pc) -> Listed {
    let limits = &FACTS.limits;
    let (mut programs, measured) = running(place, pc, Table::read_in_time);
    let share = share(measured, place);
    let (by, order): (_, fn(&Program) -> u64) = match asked.sort {
        Sort::Memory => ("memory", |one| one.memory),
        Sort::Cpu => ("cpu", |one| one.used),
        Sort::Newest => ("newest", |one| one.started),
    };
    programs.sort_by(|one, other| {
        (Reverse(order(one)), &one.name).cmp(&(Reverse(order(other)), &other.name))
    });
    let count = asked.count.unwrap_or(limits.listed);
    let windows = windows::read(place.socket.as_deref()).unwrap_or_default();
    let windows = windows::by_process(&windows);
    let processes: usize = programs.iter().map(|one| one.processes.len()).sum();
    let mut lines = vec![say(
        "all",
        "heading",
        &[
            ("programs", &programs.len().to_string()),
            ("processes", &processes.to_string()),
            ("sort", by),
            ("seconds", &number(limits.sample_s)),
        ],
    )];
    for one in programs.iter().take(count) {
        let mut processes = one.processes.clone();
        processes.sort_unstable();
        let window = processes.iter().find_map(|pid| windows.get(pid).copied());
        lines.push(row(one, window.and_then(titled), share, place));
    }
    if programs.len() > count {
        let more = (programs.len() - count).to_string();
        lines.push(say("all", "more", &[("count", &more)]));
    }
    Listed {
        text: lines.join("\n"),
        note: say("all", "note", &[]),
        shown: [],
    }
}

fn row(one: &Program, window: Option<String>, share: f64, place: &Place) -> String {
    let count = one.processes.len();
    let of = [("name", one.name.as_str()), ("count", &count.to_string())];
    let (unit, size) = if one.memory >= GIGABYTE {
        let size = one.memory as f64 / GIGABYTE as f64;
        ("gigabytes", format!("{size:.1}"))
    } else {
        ("megabytes", (one.memory / MEGABYTE).to_string())
    };
    let percent = format!("{:.0}", one.used as f64 * share);
    let mut parts = vec![
        say("all", if count == 1 { "one" } else { "many" }, &of),
        say("all", unit, &[("size", &size)]),
        say("all", "cpu", &[("percent", &percent)]),
    ];
    parts.extend(window);
    parts.extend(age(one.started, place).map(|age| say("all", "newest", &[("age", &age)])));
    parts.extend(one.never.map(|why| {
        let some = if one.stoppable {
            "some_protected"
        } else {
            "protected"
        };
        say("all", some, &[("why", why)])
    }));
    format!("- {}", parts.join(", "))
}

/// The user's programs and the seconds that their use of the processor was measured over: those that
/// passed between two readings, and never less than the wait between them.
fn running(place: &Place, pc: &dyn Pc, read: fn(&Path) -> Table) -> (Vec<Program>, f64) {
    let wait = FACTS.limits.sample_s;
    let before = Table::read(&place.processes);
    let began = Instant::now();
    pc.pause(Duration::from_secs_f64(wait));
    let table = read(&place.processes);
    let measured = began.elapsed().as_secs_f64().max(wait);
    let protection = Protection::new(&table, place.user, &place.own());
    let mut programs: Vec<Program> = Vec::new();
    let mut places = HashMap::new();
    let own = |one: &&Process| !one.has_ended() && !one.kernel && one.is_of(place.user);
    for process in table.iter().filter(own) {
        let name = table.program(topmost(process, &table, place.user));
        let at = *places.entry(name.clone()).or_insert_with(|| {
            programs.push(Program {
                name,
                processes: Vec::new(),
                memory: 0,
                used: 0,
                started: 0,
                never: None,
                stoppable: false,
            });
            programs.len() - 1
        });
        let program = &mut programs[at];
        match protection.of(process) {
            None => program.stoppable = true,
            why => program.never = program.never.or(why),
        }
        program.processes.push(process.pid);
        program.memory += table.memory(process.pid, place.page);
        program.started = program.started.max(process.started);
        let old = before.get(process.pid);
        if let Some(old) = old.filter(|old| old.started == process.started) {
            program.used += process.used.saturating_sub(old.used);
        }
    }
    (programs, measured)
}

/// The topmost process that runs the same file: a browser's for its tabs.
fn topmost<'a>(process: &'a Process, table: &'a Table, user: u32) -> &'a Process {
    let runs = table.executable(process.pid);
    let mut top = process;
    let mut seen = vec![process.pid];
    while !runs.is_empty()
        && let Some(parent) = table.get(top.parent)
        && !seen.contains(&parent.pid)
        && parent.is_of(user)
        && table.executable(parent.pid) == runs
    {
        seen.push(parent.pid);
        top = parent;
    }
    top
}
