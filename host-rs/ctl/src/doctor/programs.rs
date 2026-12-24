//! The Rust programs of Jarvis: whether each can be used, and whether `jarvisctl` starts its own.

use std::{
    fs::{self, Metadata},
    os::unix::fs::MetadataExt as _,
    path::{Path, PathBuf},
};

use jarvis_accounts::site::chosen;
use jarvis_services::{
    Role,
    builds::is_intact,
    programs::{self, BUILT, Digests, Unusable, checkouts_of, place},
    setup::quoted,
};
use serde_json::{Map, Value};

use crate::{
    doctor::{
        Known,
        sound::text,
        words::{Check, KNOWS, Part, say},
    },
    webchat,
};

const CTL: &str = "jarvis-ctl";
const WEB: &str = "jarvis-web";
const ENGINE: &str = "jarvis-engine";
const TOOLS: &str = "jarvis-tools";
const OTHERS_WRITE: u32 = 0o022;

/// The checks of every program that the settings choose.
pub(super) fn all(known: &Known) -> Part {
    let values = &known.values;
    let mut digests = Digests::new();
    let mut part = own(known, &mut digests);
    if known.strata.mode == Role::Backend {
        return part; // it answers no requests and runs no tools
    }
    let mut look = |part: &mut Part, what: &str, name, set: &str, needed| {
        let path = place(&known.checkout, &known.home, name, set);
        let why = problem(&path, name, &mut digests);
        part.add(said(known, &say(what, &[]), &path, why, needed));
    };
    if values["agent"]["engine"] == "rust" {
        let set = text(&values["agent"]["engine_program"]);
        look(&mut part, "program_engine", ENGINE, set, "program_needed");
    }
    if values["webchat"]["server"] == "rust" {
        let needed = match starts_the_web(values) {
            true => "program_starts",
            false => "program_web_needed",
        };
        let set = text(&values["webchat"]["program"]);
        look(&mut part, "program_web", WEB, set, needed);
    } else {
        let what = say("program_web_python", &[]);
        part.add(Check::new(false, what, say("program_web_python_fix", &[])).into());
    }
    let set = text(&values["webchat"]["engine_program"]);
    look(
        &mut part,
        "program_web_engine",
        ENGINE,
        set,
        "program_needed",
    );

    let path = place(
        &known.checkout,
        &known.home,
        TOOLS,
        text(&values["tools"]["program"]),
    );
    let why = problem(&path, TOOLS, &mut digests);
    let of = KNOWS.tools_of.iter();
    // What has no switch any more is always the program's work.
    let of = of.filter(|(key, _)| {
        values["tools"][key]
            .as_str()
            .is_none_or(|side| side == "rust")
    });
    let of: Vec<_> = of.map(|(_, name)| name.as_str()).collect();
    if let Some((last, before)) = of.split_last() {
        let names = match before {
            [] => (*last).to_owned(),
            before => format!("{} and {last}", before.join(", ")),
        };
        let what = say("program_tools", &[("names", &names)]);
        part.add(said(known, &what, &path, why.clone(), "program_tools_fail"));
    }
    if values["tools"]["gate"] == "rust" {
        let what = say("program_gate", &[]);
        part.add(said(known, &what, &path, why.clone(), "program_refuses"));
    }
    filters(known, why.as_deref(), &mut part);
    part
}

/// The engines that answer. An update brings the checkout's own, but not one that the settings name by
/// its path: when that is for another protocol, this version would start and answer nothing.
pub(super) fn engines(known: &Known) -> Part {
    let values = &known.values;
    let mut digests = Digests::new();
    let mut part = Part::default();
    let of_agent = values["agent"]["engine"] == "rust";
    let engines = [
        (of_agent, "program_engine", "agent"),
        (true, "program_web_engine", "webchat"),
    ];
    for (_, what, section) in engines.into_iter().filter(|(is_used, ..)| *is_used) {
        let set = text(&values[section]["engine_program"]);
        let path = place(&known.checkout, &known.home, ENGINE, set);
        let why = problem(&path, ENGINE, &mut digests);
        part.add(said(known, &say(what, &[]), &path, why, "program_needed"));
    }
    part
}

/// Which web filter is off, and why none can judge. They run in the program of the tools.
fn filters(known: &Known, why: Option<&str>, part: &mut Part) {
    let chosen = chosen(&webchat::filters_file(&known.place));
    for name in jarvis_filter::off(&chosen) {
        part.note("filter_off", &[("name", &name)]);
    }
    if let Some(why) = why {
        part.note("filter_none", &[("why", why)]);
    }
}

/// Whether `jarvis-web` is the first program of Jarvis Web, and not Python.
pub fn starts_the_web(values: &Map<String, Value>) -> bool {
    let of = &values["webchat"];
    of["server"] == "rust" && of["start"] == "rust"
}

/// The `jarvis-web` that the settings choose, or why it cannot be used and what mends that.
pub fn of_the_web(
    values: &Map<String, Value>,
    checkout: &Path,
    home: &Path,
) -> Result<PathBuf, (String, String)> {
    let path = place(checkout, home, WEB, text(&values["webchat"]["program"]));
    match problem(&path, WEB, &mut Digests::new()) {
        None => Ok(path),
        Some(why) => {
            let fix = mended(&path, checkout);
            Err((why, fix))
        }
    }
}

/// The program behind `jarvisctl`, which its script starts only when nobody else can have written
/// it.
fn own(known: &Known, digests: &mut Digests) -> Part {
    let path = place(&known.checkout, &known.home, CTL, "");
    let what = say("program_ctl", &[]);
    if path.exists()
        && let Some((why, fix)) = never_started(&known.environment)
    {
        let what = say("program_wrong", &[("what", &what), ("why", &why)]);
        return Check::new(false, what, fix).into();
    }
    let why = programs::problem(&path, CTL, KNOWS.programs[CTL].into(), digests);
    let behind = match why {
        Some(Unusable::Old(_)) => "program_behind",
        _ => "",
    };
    let why = why.map(|why| in_words(&path, why));
    said(known, &what, &path, why, behind)
}

/// Whether the script starts the program that is there. An update says so while it can go back.
pub(super) fn starts(known: &Known) -> Part {
    let about = |(why, fix): (String, String)| {
        let about = [("what", &*say("program_ctl", &[])), ("why", &why)];
        Check::new(false, say("program_wrong", &about), fix).into()
    };
    never_started(&known.environment).map_or_else(Part::default, about)
}

/// Why the script never starts the program, and what mends that (`is_own` in `scripts/jarvisctl`).
fn never_started(environment: &Path) -> Option<(String, String)> {
    let shown = |path: &Path| path.display().to_string();
    let checkout = match environment.parent() {
        Some(checkout) if environment.ends_with(".venv") => checkout,
        _ => {
            let why = say("program_environment", &[("folder", &shown(environment))]);
            return Some((why, say("program_environment_fix", &[])));
        }
    };
    let path = checkout.join(BUILT).join(CTL);
    let real = fs::canonicalize(&path).ok()?;
    if !real.starts_with(checkout) {
        let leads_out = |one: &&Path| {
            one.is_symlink() && fs::canonicalize(one).is_ok_and(|to| !to.starts_with(checkout))
        };
        let mut way: Vec<_> = path.ancestors().collect();
        way.retain(|one| one.starts_with(checkout) && *one != checkout);
        let link = way.into_iter().rev().find(leads_out).unwrap_or(&path);
        let about = [("path", &*shown(&path)), ("real", &shown(&real))];
        let installer = quoted(&shown(&checkout.join("install.sh")));
        let about_fix = [("link", &*shown(link)), ("installer", &installer)];
        let fix = say("program_outside_fix", &about_fix);
        return Some((say("program_outside", &about), fix));
    }
    let mut places: Vec<_> = real.ancestors().collect();
    places.retain(|one| one.starts_with(checkout));
    places.reverse();
    let which = |is: &dyn Fn(&Metadata) -> bool| -> Vec<String> {
        let these = places.iter();
        let these = these.filter(|one| fs::metadata(one).is_ok_and(|found| is(&found)));
        these.map(|one| shown(one)).collect()
    };
    let user = rustix::process::getuid().as_raw();
    let foreign = which(&|found| found.uid() != user);
    if !foreign.is_empty() {
        let why = say("program_foreign", &[("places", &foreign.join(", "))]);
        return Some((why, say("program_foreign_fix", &[])));
    }
    let open = which(&|found| found.mode() & OTHERS_WRITE != 0);
    if open.is_empty() {
        return None;
    }
    let words: Vec<_> = open.iter().map(|place| quoted(place)).collect();
    let command = format!("chmod go-w {}", words.join(" "));
    let why = say("program_open", &[("places", &open.join(", "))]);
    Some((why, say("program_open_fix", &[("command", &command)])))
}

/// What is said of a program. One that is `needed` has nothing in its place, so it fails without the
/// program, too, with the sentence of that name.
fn said(known: &Known, what: &str, path: &Path, why: Option<String>, needed: &str) -> Part {
    let Some(why) = why else {
        return Check::new(true, what.to_owned(), String::new()).into();
    };
    let about = [("what", what), ("why", &*why)];
    if needed.is_empty() && !path.exists() {
        let mut part = Part::default();
        part.note("program_absent", &about);
        return part;
    }
    let what = match needed {
        "" => "program_wrong",
        needed => needed,
    };
    Check::new(false, say(what, &about), mended(path, &known.checkout)).into()
}

fn is_damaged(path: &Path) -> bool {
    path.is_file() && !is_intact(path)
}

/// What mends a program that cannot be used.
fn mended(path: &Path, checkout: &Path) -> String {
    let checkouts = checkouts_of(path);
    let folder = checkouts.first().map_or(checkout, PathBuf::as_path);
    let folder = folder.join("host-rs");
    let in_folder = |name| quoted(&folder.join(name).display().to_string());
    let build = [
        ("manifest", &*in_folder("Cargo.toml")),
        ("target", &in_folder("target")),
    ];
    let fix = say("program_fix", &build);
    if checkouts.is_empty() {
        let path = path.display().to_string();
        return say("program_fix_place", &[("fix", &fix), ("path", &path)]);
    }
    if is_damaged(path)
        && let Some(checkout) = checkouts.first()
    {
        let installer = quoted(&checkout.join("install.sh").display().to_string());
        return say("program_damaged_fix", &[("installer", &installer)]);
    }
    fix
}

/// Why the program at `path` cannot be used as `name`, in words.
fn problem(path: &Path, name: &str, digests: &mut Digests) -> Option<String> {
    let why = programs::problem(path, name, KNOWS.programs[name].into(), digests)?;
    Some(in_words(path, why))
}

fn in_words(path: &Path, why: Unusable) -> String {
    let path = path.display().to_string();
    let about = [("path", &*path)];
    match why {
        Unusable::Missing => say("program_missing", &about),
        Unusable::Damaged => say("program_damaged", &about),
        Unusable::Fails => say("program_fails", &about),
        Unusable::Other => say("program_other", &about),
        Unusable::Old(checkout) => {
            let checkout = checkout.display().to_string();
            say("program_old", &[("path", &path), ("checkout", &checkout)])
        }
    }
}
