//! The Rust programs of Jarvis: whether each can be used, and whether `jarvisctl` starts its own.

use std::{
    collections::HashMap,
    fs::{self, Metadata},
    os::unix::fs::MetadataExt as _,
    path::{Component, Path, PathBuf},
    process::Command,
    time::Duration,
};

use jarvis_accounts::site::chosen;
use jarvis_program::build::{HOST, digest};
use jarvis_services::{builds::is_intact, setup::quoted};
use jarvis_settings::folders::expanded;
use jarvis_system::ran::Ran;
use serde_json::{Map, Value};

use crate::{
    doctor::{
        Known,
        sound::text,
        words::{Check, KNOWS, Part, say},
    },
    webchat,
};

/// For a program to say which version it is.
const SAYS: Duration = Duration::from_secs(10);
/// On one path, as in Linux itself.
const MOST_LINKS: usize = 40;
const BUILT: &str = "host-rs/target/release";
const CTL: &str = "jarvis-ctl";
const WEB: &str = "jarvis-web";
const ENGINE: &str = "jarvis-engine";
const TOOLS: &str = "jarvis-tools";
const OTHERS_WRITE: u32 = 0o022;

/// The digest of the sources each checkout has now, worked out once.
type Digests = HashMap<PathBuf, Option<String>>;

/// The checks of every program that the settings choose.
pub(super) fn all(known: &Known) -> Part {
    let values = &known.values;
    let mut digests = Digests::new();
    let mut part = own(known, &mut digests);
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
    let of = of.filter(|(key, _)| values["tools"][key] == "rust");
    let of: Vec<_> = of.map(|(_, name)| name.as_str()).collect();
    if let Some((last, before)) = of.split_last() {
        let names = match before {
            [] => (*last).to_owned(),
            before => format!("{} and {last}", before.join(", ")),
        };
        let what = say("program_tools", &[("names", &names)]);
        part.add(said(known, &what, &path, why.clone(), ""));
    }
    if values["tools"]["gate"] == "rust" {
        let what = say("program_gate", &[]);
        part.add(said(known, &what, &path, why.clone(), "program_refuses"));
    }
    filters(known, why.as_deref(), &mut part);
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

/// The program that is started: the one the settings name, or the checkout's own.
fn place(checkout: &Path, home: &Path, name: &str, set: &str) -> PathBuf {
    match set {
        "" => checkout.join(BUILT).join(name),
        set => expanded(set, home).unwrap_or_else(|| set.into()),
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
    let why = problem(&path, CTL, digests);
    said(known, &what, &path, why, "")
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
        let fix = say("program_outside_fix", &[("link", &shown(link))]);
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
        "" if is_damaged(path) && path.ends_with(CTL) => "program_stopped",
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

/// Why the program at `path` cannot be used as `name`.
fn problem(path: &Path, name: &str, digests: &mut Digests) -> Option<String> {
    let shown = path.display().to_string();
    let because = |what| Some(say(what, &[("path", &shown)]));
    if !path.is_file() {
        return because("program_missing");
    }
    if !is_intact(path) {
        return because("program_damaged"); // and so it is not started, not even to say what it is
    }
    let ran = Ran::of(Command::new(path).arg("--version").env_clear(), SAYS);
    let ran = ran.ok().filter(Ran::succeeded).map(|ran| ran.text());
    let said: Vec<_> = ran
        .iter()
        .flat_map(|text| text.split_whitespace())
        .collect();
    let protocol = KNOWS.programs[name].to_string();
    match *said {
        [] => return because("program_fails"),
        [one, _, "protocol", number, ..] if one == name && number == protocol => {}
        _ => return because("program_other"),
    }
    for checkout in checkouts_of(path) {
        let now = digests.entry(checkout.clone());
        let now = now.or_insert_with(|| digest(&checkout, &HOST).ok());
        let is_current =
            matches!(said.get(4..6), Some(["sources", of]) if Some(*of) == now.as_deref());
        if !is_current {
            let checkout = checkout.display().to_string();
            return Some(say(
                "program_old",
                &[("path", &shown), ("checkout", &checkout)],
            ));
        }
    }
    None
}

/// The checkouts of Jarvis that a path lies in. A link can lead from one into another, or out of all
/// of them, and hides neither side.
fn checkouts_of(path: &Path) -> Vec<PathBuf> {
    let mut found = Vec::new();
    let real = fs::canonicalize(path).unwrap_or_else(|_| path.to_owned());
    for way in ways(path).into_iter().chain([real]) {
        let is_checkout = |one: &&Path| one.join("host-rs/Cargo.toml").is_file();
        let checkout = way.ancestors().skip(1).find(is_checkout);
        if let Some(checkout) = checkout.filter(|one| !found.contains(&one.to_path_buf())) {
            found.push(checkout.to_owned());
        }
    }
    found
}

/// The path as it is named, and again after each link on it.
fn ways(path: &Path) -> Vec<PathBuf> {
    let whole = std::path::absolute(path).unwrap_or_else(|_| path.to_owned());
    let mut ways = vec![without_steps_back(&whole)];
    for _ in 1..MOST_LINKS {
        let way = &ways[ways.len() - 1];
        let mut upper: Vec<_> = way.ancestors().collect();
        upper.reverse();
        let Some(link) = upper.into_iter().find(|one| one.is_symlink()) else {
            break;
        };
        let (Ok(to), Ok(rest)) = (fs::read_link(link), way.strip_prefix(link)) else {
            break;
        };
        let parent = link.parent().unwrap_or(link);
        let mut next = parent.join(to);
        if rest != Path::new("") {
            next.push(rest);
        }
        ways.push(without_steps_back(&next));
    }
    ways
}

/// A path without `.` and `..`, each of which takes the name before it away.
fn without_steps_back(path: &Path) -> PathBuf {
    let mut whole = PathBuf::new();
    for part in path.components() {
        match part {
            Component::ParentDir => {
                whole.pop();
            }
            Component::CurDir => {}
            part => whole.push(part),
        }
    }
    whole
}
