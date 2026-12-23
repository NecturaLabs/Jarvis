//! `jarvisctl forget --everything`: deletes what Jarvis kept about its user.
//!
//! What goes is in `contracts/kept.json`, which Python reads too.

use std::{
    collections::HashMap,
    ffi::{OsStr, OsString},
    fs::{self, File},
    io::{self, BufRead as _, Write as _},
    os::{fd::OwnedFd, unix::ffi::OsStrExt as _},
    path::{Path, PathBuf},
    process::ExitCode,
    sync::LazyLock,
};

use jarvis_services::{
    Place, profiles,
    systemd::Systemd,
    trouble,
    units::{JARVIS, STRATA},
};
use jarvis_settings::words::strip;
use rustix::{
    fs::{
        AtFlags, CWD, Dir, FileType, FlockOperation, Mode, OFlags, fcntl_getfl, flock, fstat,
        makedev, openat, statat, unlinkat,
    },
    io::Errno,
};
use serde::Deserialize;

use crate::{door::Answer, journal::is_coloured, line::filled};

/// `contracts/kept.json`.
#[derive(Deserialize)]
struct Kept {
    goes: Vec<Kind>,
    /// What the name of a file gets at its end when the file is set aside because it is damaged.
    set_aside: Vec<String>,
    phrase: String,
    said: HashMap<String, String>,
}

/// One kind of thing that is kept, and where, from the state folder on.
#[derive(Deserialize)]
struct Kind {
    what: String,
    places: Vec<PathBuf>,
    /// The profile in whose folder both profiles have it.
    of: Option<String>,
    /// The only profile that deletes it.
    r#in: Option<String>,
}

/// Every request holds this lock with others while it is answered.
const ANSWERING: &str = "mode-answering.lock";

static KEPT: LazyLock<Kept> = LazyLock::new(|| {
    #[expect(
        clippy::expect_used,
        reason = "the file is part of the program, and tests read it"
    )]
    serde_json::from_str(include_str!("../../../contracts/kept.json")).expect("what is kept")
});

fn said(name: &str, about: &[(&str, &str)]) -> String {
    filled(&KEPT.said[name], about)
}

/// Asks and then deletes, or says why not now.
pub fn answer(place: &Place) -> Answer {
    match wait(place) {
        Err(why) => Answer::Goes(Box::new(move || {
            eprintln!("{why}");
            ExitCode::from(2)
        })),
        Ok(voice) => {
            let place = place.clone();
            Answer::Goes(Box::new(move || {
                // No voice service starts until this is over.
                let _voice = voice;
                asked(&place).unwrap_or(ExitCode::FAILURE)
            }))
        }
    }
}

/// Holds the voice service off. Says why nothing can be deleted now.
fn wait(place: &Place) -> Result<File, String> {
    let state = Path::new(&place.state);
    let free = |name: &str| {
        let path = state.join(name);
        lock(&path).map_err(|error| said("cannot_check", &[("why", &told(error, &path))]))
    };
    let voice = free("voice-service.lock")?;
    let systemd = Systemd { place };
    let runs = |unit| matches!(&*systemd.state(unit), "active" | "activating" | "reloading");
    let voice = voice.filter(|_| !runs(JARVIS));
    let voice = voice.ok_or_else(|| said("voice_runs", &[]))?;
    if runs(STRATA) {
        return Err(said("model_runs", &[]));
    }
    match free(ANSWERING)? {
        Some(_) => Ok(voice),
        None => Err(said("answering", &[])),
    }
}

/// Takes a lock. `None` when another program holds it.
fn lock(path: &Path) -> Result<Option<File>, Errno> {
    let flags = OFlags::RDWR | OFlags::CREATE | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let file = File::from(openat(CWD, path, flags, Mode::RUSR | Mode::WUSR)?);
    match flock(&file, FlockOperation::NonBlockingLockExclusive) {
        Ok(()) => Ok(Some(file)),
        Err(Errno::WOULDBLOCK) => Ok(None),
        Err(error) => Err(error),
    }
}

/// Deletes nothing unless all it says before was written and the phrase was typed.
fn asked(place: &Place) -> io::Result<ExitCode> {
    let mut out = io::stdout();
    let found = present(place);
    let is_shown = is_shown();
    if is_shown && found.is_empty() {
        writeln!(out, "{}", said("nothing", &[]))?;
        return Ok(ExitCode::SUCCESS);
    }
    if !is_shown || ask(&mut out, &found).is_err() {
        eprintln!("{}", said("not_shown", &[]));
        return Ok(ExitCode::from(2));
    }
    let mut typed = Vec::new();
    io::stdin().lock().read_until(b'\n', &mut typed)?;
    let typed = String::from_utf8_lossy(&typed).to_lowercase();
    if strip(&typed) != KEPT.phrase {
        writeln!(out, "{}", said("not_deleted", &[]))?;
        return Ok(ExitCode::FAILURE);
    }
    // A request that began at the question would write its words again, and one that begins now
    // waits until all is deleted.
    let answering = Path::new(&place.state).join(ANSWERING);
    let why = match lock(&answering) {
        Ok(Some(free)) => return Ok(forget(place, &free)),
        Ok(None) => said("answering", &[]),
        Err(error) => said("cannot_check", &[("why", &told(error, &answering))]),
    };
    eprintln!("{why}");
    Ok(ExitCode::from(2))
}

/// Says what goes and what stays, and asks for the phrase.
fn ask(out: &mut impl io::Write, found: &[(&str, PathBuf, Vec<PathBuf>)]) -> io::Result<()> {
    writeln!(out, "{}", said("deletes", &[]))?;
    for (what, ..) in found {
        writeln!(out, "{}", said("one", &[("what", what)]))?;
    }
    writeln!(out, "{}", said("leaves", &[]))?;
    write!(out, "{}", said("ask", &[("phrase", &KEPT.phrase)]))?;
    out.flush()
}

/// Whether what this says goes anywhere. In place of an output that was closed before the start, Rust
/// opens the null device, for reading too; a shell that sends an output there opens it to write.
fn is_shown() -> bool {
    let out = io::stdout();
    let is_null = fstat(&out).is_ok_and(|out| out.st_rdev == makedev(1, 3));
    // Rust's output counts as written when it is open for reading only.
    fcntl_getfl(&out)
        .is_ok_and(|how| how.contains(OFlags::WRONLY) || (how.contains(OFlags::RDWR) && !is_null))
}

/// Deletes all there is and says so, while no request can begin.
fn forget(place: &Place, _free: &File) -> ExitCode {
    let mut out = io::stdout();
    let mut failed = Vec::new();
    // Deleting goes on when no one listens any more.
    let mut tell = |line: String| _ = writeln!(out, "{line}");
    for (what, state, places) in present(place) {
        match places.iter().try_for_each(|place| delete(&state, place)) {
            Ok(()) => tell(format!(
                "{} {}",
                mark("ok", "32"),
                said("deleted", &[("what", what)])
            )),
            Err(why) => failed.push(format!("{what}: {why}")),
        }
    }
    for what in &failed {
        let (failed, hand) = (said("failed", &[("what", what)]), said("by_hand", &[]));
        tell(format!("{} {failed}  -> {hand}", mark("FAIL", "1;31")));
    }
    match failed.is_empty() {
        true => ExitCode::SUCCESS,
        false => ExitCode::FAILURE,
    }
}

/// How a line of a check begins, as `cliout.py` writes it.
fn mark(word: &str, colour: &str) -> String {
    marked(word, colour, is_coloured())
}

pub fn marked(word: &str, colour: &str, coloured: bool) -> String {
    match coloured {
        true => format!("\x1b[{colour}m{word:<4}\x1b[0m"),
        false => format!("{word:<4}"),
    }
}

/// What there is of each kind that the profile deletes: the state folder that holds it, and its
/// places there with the copies set aside.
fn present(place: &Place) -> Vec<(&'static str, PathBuf, Vec<PathBuf>)> {
    let profile = profiles::name(place);
    let goes = KEPT.goes.iter();
    let goes = goes.filter(|kind| kind.r#in.as_deref().is_none_or(|only| only == profile));
    let kinds = goes.map(|kind| {
        let state = PathBuf::from(match kind.of {
            Some(_) => place.live_state(),
            None => place.state.clone(),
        });
        let places = kind.places.iter().flat_map(|place| {
            let mut all = vec![place.clone()];
            all.extend(set_aside(&state, place));
            all
        });
        let there = places.filter(|place| fs::symlink_metadata(state.join(place)).is_ok());
        let there = there.collect::<Vec<_>>();
        (&*kind.what, state, there)
    });
    kinds.filter(|(.., places)| !places.is_empty()).collect()
}

/// The copies of a file that were set aside.
fn set_aside(state: &Path, place: &Path) -> Vec<PathBuf> {
    let (Some(name), Some(within)) = (place.file_name(), place.parent()) else {
        return Vec::new();
    };
    let is_copy = |file: &OsString| {
        let end = file.as_bytes().strip_prefix(name.as_bytes());
        end.is_some_and(|end| {
            let mut marks = KEPT.set_aside.iter();
            marks.any(|mark| end.starts_with(mark.as_bytes()))
        })
    };
    let files = fs::read_dir(state.join(within)).into_iter().flatten();
    let names = files.flatten().map(|file| file.file_name());
    let mut copies: Vec<_> = names
        .filter(is_copy)
        .map(|file| within.join(file))
        .collect();
    copies.sort_unstable();
    copies
}

/// A folder itself, never what a link leads to.
const FOLDER: OFlags = OFlags::DIRECTORY
    .union(OFlags::NOFOLLOW)
    .union(OFlags::CLOEXEC);
/// To go through a folder, which asks for no right to list it.
const WAY: OFlags = OFlags::PATH.union(OFlags::CLOEXEC);

/// Deletes what is at a place in the state folder: a folder with what is in it, a link itself. No
/// link on the way there is followed. An error says what could not be deleted and why.
fn delete(state: &Path, place: &Path) -> Result<(), String> {
    let mut path = state.to_owned();
    let mut within = openat(CWD, state, WAY, Mode::empty()).map_err(|error| told(error, state))?;
    for part in place.parent().into_iter().flatten() {
        path.push(part);
        within = match openat(&within, part, WAY | FOLDER, Mode::empty()) {
            Err(Errno::NOTDIR | Errno::LOOP) => {
                let folder = path.to_string_lossy();
                return Err(said("behind_link", &[("folder", &folder)]));
            }
            folder => folder.map_err(|error| told(error, &path))?,
        };
    }
    let name = place.file_name().unwrap_or_default();
    remove(&within, name, &path.join(name)).or_else(|(error, path)| match error {
        Errno::NOENT => Ok(()),
        error => Err(told(error, &path)),
    })
}

fn told(error: Errno, path: &Path) -> String {
    trouble(&error.into(), &path.to_string_lossy())
}

/// Removes what has this name in an open folder. The path is only for the error, which names the
/// folder of a file that could not be deleted, as Python does: its rights are what is wrong.
fn remove(within: &OwnedFd, name: &OsStr, path: &Path) -> Result<(), (Errno, PathBuf)> {
    let failed = |error| (error, path.to_owned());
    let found = statat(within, name, AtFlags::SYMLINK_NOFOLLOW).map_err(failed)?;
    if FileType::from_raw_mode(found.st_mode) != FileType::Directory {
        return unlinkat(within, name, AtFlags::empty()).map_err(failed);
    }
    // One that became a link since is not opened.
    let folder = openat(within, name, OFlags::RDONLY | FOLDER, Mode::empty()).map_err(failed)?;
    let (mut files, mut folders) = (Vec::new(), Vec::new());
    let listed = folder.try_clone().map_err(|_| failed(Errno::MFILE))?;
    for entry in Dir::new(listed).map_err(failed)? {
        let entry = entry.map_err(failed)?;
        let name = OsStr::from_bytes(entry.file_name().to_bytes());
        match entry.file_type() {
            _ if name == "." || name == ".." => {}
            FileType::Directory => folders.push(name.to_owned()),
            _ => files.push(name.to_owned()),
        }
    }
    let gone = |done| match done {
        Err((Errno::NOENT, _)) => Ok(()), // by itself
        done => done,
    };
    // In Python's order, so that the first that cannot be deleted is the same.
    for name in files {
        gone(remove(&folder, &name, path))?;
    }
    for name in folders.iter().rev() {
        gone(remove(&folder, name, &path.join(name)))?;
    }
    unlinkat(within, name, AtFlags::REMOVEDIR).map_err(failed)
}
