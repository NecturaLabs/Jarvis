//! What lies around Jarvis: who can read what it keeps, its workspace, the Spotify login, the
//! user's guides, an older config file, and what is newer.

use std::{
    collections::{BTreeSet, HashMap},
    fs,
    os::unix::fs::PermissionsExt as _,
    path::Path,
    path::PathBuf,
    sync::LazyLock,
};

use jarvis_contracts::AUDIT;
use jarvis_services::{
    lifecycle::Talk,
    plugins,
    runner::Runner,
    setup::quoted,
    steps::Steps,
    strataupdate::Installed,
    text_of,
    update::{self, Last},
    workspace,
};
use jarvis_settings::newest;
use serde_json::{Map, Value};

use crate::{
    doctor::{
        Known,
        sound::text,
        words::{Check, KNOWS, Part, say},
    },
    overview::Login,
};

const OTHERS: u32 = 0o077;

/// Whether only the user can read what Jarvis keeps. Nothing is changed.
pub fn private_places(known: &Known) -> Part {
    let place = &known.place;
    let mode = |path: &Path| {
        let found = fs::metadata(path).ok()?;
        Some(found.permissions().mode() & 0o7777)
    };
    let entries = fs::read_dir(&place.config).into_iter().flatten().flatten();
    let files = entries.filter(|entry| entry.file_type().is_ok_and(|kind| kind.is_file()));
    let mut files: Vec<_> = files.map(|file| file.path()).collect();
    files.sort();
    let folders = [&place.config, &place.state].map(PathBuf::from);
    let places = folders
        .into_iter()
        .chain(files)
        .chain([place.strata_log().into()]);
    let open = places.filter_map(|path| Some((mode(&path)?, path)));
    let open: Vec<_> = open.filter(|(mode, _)| mode & OTHERS != 0).collect();
    if open.is_empty() {
        return Check::new(true, say("private", &[]), String::new()).into();
    }
    let shown = open
        .iter()
        .map(|(mode, path)| format!("{} ({mode:04o})", path.display()));
    let shown: Vec<_> = shown.collect();
    let words: Vec<_> = open
        .iter()
        .map(|(_, path)| quoted(&path.to_string_lossy()))
        .collect();
    let what = say("not_private", &[("places", &shown.join(", "))]);
    Check::new(false, what, format!("chmod go-rwx {}", words.join(" "))).into()
}

/// Jarvis's own folder among the user's files.
pub fn workspace(known: &Known) -> Part {
    let folder = workspace::folder(&known.values, &known.home);
    if let Some(why) = workspace::trouble(Path::new(&folder), false) {
        let about = [("folder", &*folder), ("why", &why)];
        return Check::of(false, "workspace_wrong", "workspace_fix", &about).into();
    }
    let what = match Path::new(&folder).is_dir() {
        true => "workspace",
        false => "workspace_unmade",
    };
    Check::new(true, say(what, &[("folder", &folder)]), String::new()).into()
}

/// The login at Spotify, which ends half a year after it was given whether it is used or not.
pub fn spotify(known: &Known, essential: bool) -> Part {
    let mut part = Part::default();
    let settings = &known.values["spotify"];
    if text(&settings["client_id"]).is_empty() {
        part.note("spotify_off", &[]);
        return part;
    }
    let Login {
        is_well: ok,
        what,
        fix,
        scopes: granted,
    } = Login::of(&known.place);
    if !ok && essential {
        part.note("spotify_note", &[("what", &what), ("fix", &fix)]);
    } else {
        part.check(Check::new(ok, what, fix));
    }
    let granted: BTreeSet<_> = granted.iter().map(String::as_str).collect();
    if !granted.is_empty() {
        let wanted = wanted(settings["playlist_changes"] == true);
        let missing: Vec<_> = wanted.difference(&granted).copied().collect();
        if !missing.is_empty() {
            part.note("spotify_lacks", &[("scopes", &missing.join(", "))]);
        }
    }
    part
}

/// The permissions that Jarvis asks for.
fn wanted(playlist_changes: bool) -> BTreeSet<&'static str> {
    static SCOPES: LazyLock<[Vec<String>; 2]> = LazyLock::new(|| {
        let spotify = include_str!("../../../../contracts/spotify.json");
        let spotify: Value = serde_json::from_str(spotify).unwrap_or_default();
        ["scopes", "playlist_scopes"].map(|list| {
            let list = spotify[list].as_array().into_iter().flatten();
            list.map(|scope| text(scope).to_owned()).collect()
        })
    });
    let own = SCOPES.iter().take(1 + usize::from(playlist_changes));
    own.flatten().map(String::as_str).collect()
}

/// What the next save or update writes into a config file of an older release.
pub fn migration(known: &Known) -> Part {
    let mut part = Part::default();
    let (found, now) = (known.migration.found, newest());
    if found < now {
        let kept = format!("{}.v{found}.bak", known.place.settings_file());
        let about = [
            ("found", &*found.to_string()),
            ("newest", &now.to_string()),
            ("kept", &kept),
        ];
        part.note("schema", &about);
        for note in &known.migration.notes {
            part.note("migration", &[("note", note)]);
        }
    }
    part
}

/// The user's own guides.
pub fn around(known: &Known) -> Part {
    let mut part = Part::default();
    let folder = format!("{}/skills", known.place.config);
    let (count, left_out) = jarvis_tools_guides::own_guides(Path::new(&folder));
    if count > 0 {
        let count = count.to_string();
        part.note("skills", &[("count", &count), ("folder", &folder)]);
    }
    let most = KNOWS.most_skipped;
    for why in left_out.iter().take(most) {
        part.note("skill_left_out", &[("why", why)]);
    }
    if left_out.len() > most {
        let more = (left_out.len() - most).to_string();
        part.note("skills_left_out", &[("count", &more)]);
    }
    part
}

/// A tone of an older release, which counts as one more trait.
pub fn persona(known: &Known) -> Part {
    let mut part = Part::default();
    if !text(&known.values["persona"]["tone"]).is_empty() {
        part.note("tone", &[]);
    }
    part
}

struct Nobody;

impl Talk for Nobody {
    fn line(&mut self, _line: &str) {}
    fn warn(&mut self, _line: &str) {}
}

/// What is newer of Jarvis and Strata. Nothing is fetched for Jarvis; Strata is asked for its feed.
pub fn updates(known: &Known, only_strata: bool) -> Part {
    let last = |event| last(known, event);
    let strata = last("strata-update");
    let mut ways = Runner::of_a_look(&known.place);
    let notes = if only_strata {
        let here = Installed::here(&known.strata, &known.place, &mut ways);
        let last = strata.map(|last| last.result).unwrap_or_default();
        here.map(|mut here| here.note(&last)).into_iter().collect()
    } else {
        let mut steps = Steps {
            place: &known.place,
            ways: &mut ways,
            talk: &mut Nobody,
            audit: &|_, _| {},
            quiet: true,
        };
        let jarvis = last("update");
        let notes = update::notes(&mut steps, jarvis.as_ref(), strata.as_ref());
        notes.unwrap_or_default() // the settings, which were read before
    };
    let checks = Vec::new();
    Part { checks, notes }
}

/// The enabled plugins: their commits, updates that failed or wait, and guides that were left out.
pub fn plugins(known: &Known) -> Part {
    let (place, values) = (&known.place, &known.values);
    let names = plugins::repositories(values);
    let mut last = HashMap::new();
    for event in events(known).filter(|event| event.get("event").is_some_and(|of| of == "plugin")) {
        let name = event.get("name").and_then(Value::as_str);
        if let Some(name) = names.iter().find(|one| Some(&***one) == name) {
            last.entry(name.clone()).or_insert(event);
        }
        if last.len() == names.len() {
            break;
        }
    }
    Part {
        notes: plugins::notes(place, values, &mut Runner::of_a_look(place), &last),
        ..Part::default()
    }
}

/// The newest event of a kind.
fn last(known: &Known, event: &str) -> Option<Last> {
    let row = events(known).find(|row| row.get("event").is_some_and(|of| of == event))?;
    let said = |name, otherwise: &str| row.get(name).map_or_else(|| otherwise.to_owned(), text_of);
    Some(Last {
        result: said("result", "unknown"),
        at: said("ts", "unknown time"),
    })
}

/// What the audit log holds, the newest event first, then the older logs beside it.
fn events(known: &Known) -> impl Iterator<Item = Map<String, Value>> {
    const OLDER: usize = AUDIT.at("older_logs").whole();
    let file = PathBuf::from(format!("{}/audit.jsonl", known.place.state));
    let older = (1..=OLDER + 1).map(|number| format!("audit.jsonl.{number}"));
    let files: Vec<_> = older.map(|name| file.with_file_name(name)).collect();
    let files = [file].into_iter().chain(files);
    files.flat_map(|file| {
        let mut read = fs::read(file).unwrap_or_default();
        std::iter::from_fn(move || {
            while !read.is_empty() {
                let begin = read.iter().rposition(|&byte| byte == b'\n');
                let line = read.split_off(begin.map_or(0, |at| at + 1));
                read.truncate(begin.unwrap_or_default());
                if let Ok(event) = serde_json::from_slice(&line) {
                    return Some(event);
                }
            }
            None
        })
    })
}
