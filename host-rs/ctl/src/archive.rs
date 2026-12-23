//! `jarvisctl archive`: the kept conversations and recordings in one private ZIP.
//!
//! The file has no name until it is whole, so nothing half written stays, however this ends. What
//! Python reads otherwise, or has to say something about, is left to it before the file has one.

use std::{
    collections::HashSet,
    env,
    fs::{self, File},
    io::{self, BufWriter, ErrorKind, Write},
    os::{fd::AsRawFd as _, unix::fs::MetadataExt as _},
    path::{Path, PathBuf},
};

use jarvis_services::holds;
use jarvis_settings::folders::pure;
use jiff::ZonedDateTime;
use rustix::{
    fs::{AtFlags, CWD, Dir, Mode, OFlags, linkat, openat},
    io::Errno,
};
use serde::Deserialize;
use serde_json::{Map, Value};
use zip::{
    CompressionMethod, DateTime, ZipWriter,
    write::{SimpleFileOptions, StreamWriter},
};

use crate::{
    agent, journal,
    line::{Asked, LINE, filled},
    logs, private,
};

/// How many older audit logs there may be beside the current one, as in `contracts/kept.json`. The
/// last is there only while they are moved.
const OLDER_LOGS: u32 = 6;
/// More than any file of text that Jarvis keeps.
const LONGEST: u64 = 1 << 28;

logs::pattern!(RECORDING, r"^(?:utterance|output)-\d+\.wav$");
logs::pattern!(SESSION, "^[A-Za-z0-9][A-Za-z0-9_-]*$");

type Zip = ZipWriter<StreamWriter<UntilItBreaks<File>>>;

/// Writes the archive and says what is in it. `None` for Python.
pub fn answer(asked: &Asked, for_agent: bool, state: &Path) -> Option<String> {
    let destination = pure(asked.value("destination")?);
    let free = fs::symlink_metadata(&destination).err()?;
    if free.kind() != ErrorKind::NotFound {
        return None;
    }
    let input = match asked.value("--input-recordings") {
        Some(folder) => {
            let folder = PathBuf::from(pure(folder));
            Some(folder.is_dir().then_some(folder)?)
        }
        None => env::var_os("JARVIS_DEBUG_AUDIO_DIR")
            .filter(|folder| !folder.is_empty())
            .map(PathBuf::from)
            .filter(|folder| folder.is_dir()),
    };
    let file = unnamed(Path::new(&destination).parent()?)?;
    let mut zip = ZipWriter::new_stream(UntilItBreaks {
        out: BufWriter::new(file.try_clone().ok()?),
        broke: false,
    });

    let mut members = HashSet::new();
    let user = match input {
        Some(folder) => recordings(&mut zip, &folder, "user", "utterance", &mut members)?,
        None => 0,
    };
    let recorded = state.join("recordings");
    let own = recordings(&mut zip, &recorded, "jarvis", "output", &mut members)?;
    let mut transcripts = chats(&state.join("chat-archive"))?;
    transcripts.append(&mut logged(state, &members)?);
    let now = options().last_modified_time(now()?);
    for (name, text) in &transcripts {
        zip.start_file(format!("transcripts/{name}.txt"), now)
            .ok()?;
        zip.write_all(text.as_bytes()).ok()?;
    }
    zip.start_file("README.txt", now).ok()?;
    zip.write_all(LINE.archive.readme.concat().as_bytes())
        .ok()?;

    let counts = [transcripts.len(), user, own];
    let said = said(&destination, counts, for_agent);
    zip.finish().ok()?.into_inner().whole()?.sync_all().ok()?;
    named(&file, &destination)?;
    Some(said)
}

fn said(destination: &str, [transcripts, user, own]: [usize; 3], for_agent: bool) -> String {
    if for_agent {
        let mut fields = Map::new();
        fields.insert("path".into(), destination.into());
        fields.insert("transcripts".into(), transcripts.into());
        fields.insert("user_recordings".into(), user.into());
        fields.insert("jarvis_recordings".into(), own.into());
        return agent::told("archive", fields, &[], 0);
    }
    let about = [
        ("transcripts", &*transcripts.to_string()),
        ("user", &user.to_string()),
        ("jarvis", &own.to_string()),
        ("path", destination),
    ];
    let said = filled(&LINE.archive.said["saved"], &about);
    if journal::is_coloured() {
        format!("\x1b[36mnote\x1b[0m {said}\n")
    } else {
        format!("note {said}\n")
    }
}

/// A private file in this folder that has no name yet. A drive that has none of those has no
/// second names for a file either, without which Python makes no archive.
fn unnamed(folder: &Path) -> Option<File> {
    let folder = match folder.as_os_str().is_empty() {
        true => Path::new("."),
        false => folder,
    };
    let flags = OFlags::TMPFILE | OFlags::WRONLY | OFlags::CLOEXEC;
    let file = openat(CWD, folder, flags, Mode::RUSR | Mode::WUSR).ok()?;
    Some(file.into())
}

/// Gives the file its name, unless there is something of that name by now.
fn named(file: &File, destination: &str) -> Option<()> {
    let open = format!("/proc/self/fd/{}", file.as_raw_fd());
    linkat(CWD, open, CWD, destination, AtFlags::SYMLINK_FOLLOW).ok()
}

/// A way out that takes everything once it broke. The archive writes its end when it is dropped,
/// and would say on the standard error that it could not.
struct UntilItBreaks<W: Write> {
    out: BufWriter<W>,
    broke: bool,
}

impl<W: Write> UntilItBreaks<W> {
    /// What was written to, if it took everything. One that took more after it broke has a hole.
    fn whole(self) -> Option<W> {
        let out = self.out.into_inner().ok()?;
        (!self.broke).then_some(out)
    }
}

impl<W: Write> Write for UntilItBreaks<W> {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        if self.broke {
            return Ok(bytes.len());
        }
        let written = self.out.write(bytes);
        self.broke = written.is_err();
        written
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn options() -> SimpleFileOptions {
    SimpleFileOptions::default()
        .compression_method(CompressionMethod::Deflated)
        .unix_permissions(0o600)
}

fn now() -> Option<DateTime> {
    let now = ZonedDateTime::now();
    let small = |number: i8| u8::try_from(number).ok();
    DateTime::from_date_and_time(
        now.year().try_into().ok()?,
        small(now.month())?,
        small(now.day())?,
        small(now.hour())?,
        small(now.minute())?,
        small(now.second())?,
    )
    .ok()
}

/// Copies the recordings of one speaker, and returns how many there are.
fn recordings(
    zip: &mut Zip,
    folder: &Path,
    source: &str,
    prefix: &str,
    members: &mut HashSet<String>,
) -> Option<usize> {
    let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let folder = match openat(CWD, folder, flags | OFlags::DIRECTORY, Mode::empty()) {
        Err(Errno::NOENT) => return Some(0),
        folder => folder.ok()?,
    };
    let mut names = Vec::new();
    for file in Dir::read_from(&folder).ok()? {
        let file = file.ok()?;
        let name = file.file_name().to_str().ok();
        let is_one = |name: &&str| {
            let after = name.strip_prefix(prefix);
            after.is_some_and(|after| after.starts_with('-')) && RECORDING.is_match(name)
        };
        names.extend(name.filter(is_one).map(str::to_owned));
    }
    names.sort_unstable();
    let mut copied = 0;
    for name in names {
        let file = openat(&folder, &name, flags | OFlags::NONBLOCK, Mode::empty());
        let mut file = match file {
            Err(Errno::NOENT) => continue,
            file => File::from(file.ok()?),
        };
        if !private::is_own(&file.metadata().ok()?) {
            return None;
        }
        let member = format!("audio/{source}/{name}");
        let options = options().last_modified_time(DateTime::default());
        zip.start_file(&member, options.large_file(true)).ok()?;
        io::copy(&mut file, zip).ok()?;
        members.insert(member);
        copied += 1;
    }
    Some(copied)
}

/// The conversations by the names of their files, in the order in which they are written.
type Transcripts = Vec<(String, String)>;

fn of<'a>(transcripts: &'a mut Transcripts, name: &str) -> Option<&'a mut String> {
    // The one that goes on is mostly the last one.
    let mut found = transcripts.iter_mut().rev();
    found.find(|(one, _)| one == name).map(|(_, text)| text)
}

fn add(transcripts: &mut Transcripts, name: &str, line: &str) {
    match of(transcripts, name) {
        Some(text) => text.push_str(line),
        None => transcripts.push((name.into(), line.into())),
    }
}

/// What is read of an event in a log.
#[derive(Deserialize)]
struct Row {
    #[serde(default)]
    event: Value,
    #[serde(default = "nothing")]
    ts: Value,
    #[serde(default = "nothing")]
    text: Value,
    #[serde(default)]
    stopped: Value,
    #[serde(default)]
    source: Value,
    #[serde(default)]
    origin: Value,
    #[serde(default)]
    via: Value,
    #[serde(default)]
    session: Value,
    #[serde(default)]
    action: Value,
    #[serde(default)]
    speaker: Value,
    #[serde(default)]
    input_recording: Value,
    #[serde(default)]
    filename: Value,
}

fn nothing() -> Value {
    Value::String(String::new())
}

/// The events of a log. A line that ends too early was cut by a crash, or is being written. One
/// that is `None` may be JSON to Python.
fn rows(text: &str) -> impl Iterator<Item = Option<Row>> {
    let objects = text.split(agent::BREAKS).filter(|line| {
        let line = line.trim_start_matches([' ', '\t']);
        line.starts_with('{')
    });
    objects.filter_map(|line| match serde_json::from_str(line) {
        Err(cut) if cut.is_eof() => None,
        row => Some(row.ok()),
    })
}

/// The line for an event, empty when it is neither a request nor a reply. `None` for one that
/// Jarvis does not write.
fn line(row: &Row, in_chat: bool, scheduled: bool) -> Option<String> {
    let event = row.event.as_str().unwrap_or_default();
    if !matches!(event, "request" | "reply") {
        return Some(String::new());
    }
    let (stamp, text) = (row.ts.as_str()?, row.text.as_str()?);
    let words = |name: &str| &*LINE.archive.said[name];
    let mut said = String::new();
    if !stamp.is_empty() {
        said = format!("[{stamp}] ");
    }
    let speaker = match event {
        "reply" => "jarvis",
        _ if scheduled => "scheduled",
        _ if row.source == "note" => "note",
        _ if row.origin == "pc_audio" => "pc_audio",
        _ if in_chat || holds(&row.via) => "owner",
        _ => "request",
    };
    let is_silent = event == "reply" && text.is_empty();
    said += words(speaker);
    said += ": ";
    said += if is_silent { words("no_reply") } else { text };
    if event == "reply" && holds(&row.stopped) {
        said += words("stopped");
    }
    Some(said + "\n")
}

/// The files in a folder whose names end in `.json` with a session before it, by the whole name.
fn sessions(folder: &Path) -> Vec<String> {
    // Without the folder, or the right to read it, there are none.
    let files = fs::read_dir(folder).into_iter().flatten().flatten();
    let mut names: Vec<_> = files
        .filter_map(|file| file.file_name().into_string().ok())
        .filter(|name| {
            name.strip_suffix(".json")
                .is_some_and(|name| SESSION.is_match(name))
        })
        .collect();
    names.sort_unstable();
    names
}

fn chats(folder: &Path) -> Option<Transcripts> {
    let mut found = Transcripts::new();
    for file in sessions(folder) {
        let session = file.strip_suffix(".json")?;
        let text = private::text(&folder.join(&file), LONGEST)?.unwrap_or_default();
        let chat = match serde_json::from_str::<Value>(&text) {
            _ if text.is_empty() => Value::Null,
            Err(cut) if cut.is_eof() => continue,
            chat => chat.ok()?,
        };
        let of_first_version = match &chat["version"] {
            Value::Bool(first) => *first,
            version => version.as_f64() == Some(1.0),
        };
        let mut lines = String::new();
        if of_first_version {
            let log = chat["log"].as_array().into_iter().flatten();
            for row in log.filter(|row| row.is_object()) {
                lines += &line(&Row::deserialize(row).ok()?, true, false)?;
            }
        } else {
            let log = folder.join(format!("{session}.log.jsonl"));
            for row in rows(&private::text(&log, LONGEST)?.unwrap_or_default()) {
                lines += &line(&row?, true, false)?;
            }
        }
        if !lines.is_empty() {
            found.push((format!("chat-{session}"), lines));
        }
    }
    Some(found)
}

/// The conversations in the audit log: those of other programs first, then the spoken ones.
fn logged(state: &Path, members: &HashSet<String>) -> Option<Transcripts> {
    let folder = state.join("acp-sessions");
    let mut kept = HashSet::new();
    for file in sessions(&folder) {
        // As Python, which reads each to see that it is the user's own.
        if file.starts_with("jarvis-") && private::text(&folder.join(&file), LONGEST)?.is_some() {
            kept.insert(file.strip_suffix(".json")?.to_owned());
        }
    }
    let mut voice = Voice {
        members,
        found: Transcripts::new(),
        session: 1,
        scheduled: false,
    };
    let mut found = Transcripts::new();
    for text in audit_logs(state)? {
        for row in rows(&text) {
            let row = row?;
            if row.via == "voice" {
                voice.heard(&row)?;
                continue;
            }
            let session = row.session.as_str();
            let name = match row.via.as_str() {
                Some("acp") => match session.filter(|session| kept.contains(*session)) {
                    Some(session) => format!("acp-{session}"),
                    None => continue,
                },
                Some("ask") => match session.filter(|session| SESSION.is_match(session)) {
                    Some(session) => format!("ask-{session}"),
                    None => "ask".into(),
                },
                None if row.via.is_null() => "legacy".into(),
                _ => continue,
            };
            let line = line(&row, false, false)?;
            if !line.is_empty() {
                add(&mut found, &name, &line);
            }
        }
    }
    found.append(&mut voice.found);
    Some(found)
}

/// The texts of the audit logs, the oldest first. When one log takes the place of the next while
/// they are read, an entry could be there twice or not at all, so they are read again.
fn audit_logs(state: &Path) -> Option<Vec<String>> {
    let older = (1..=OLDER_LOGS).rev();
    let mut logs: Vec<_> = older
        .map(|number| state.join(format!("audit.jsonl.{number}")))
        .collect();
    logs.push(state.join("audit.jsonl"));
    let which = || -> Option<Vec<_>> {
        let each = logs.iter().map(|log| match fs::symlink_metadata(log) {
            Err(missing) if missing.kind() == ErrorKind::NotFound => Some(None),
            found => found.ok().map(|found| Some((found.dev(), found.ino()))),
        });
        each.collect()
    };
    (0..3).find_map(|_| {
        let before = which()?;
        let texts = logs.iter().map(|log| private::text(log, LONGEST));
        let texts: Option<Vec<_>> = texts
            .map(|text| text.map(Option::unwrap_or_default))
            .collect();
        (before == which()?).then_some(texts)?
    })
}

/// The spoken conversations. One ends when the service starts and when it forgets.
struct Voice<'a> {
    members: &'a HashSet<String>,
    found: Transcripts,
    session: usize,
    /// Whether the next request is one that the user had planned.
    scheduled: bool,
}

impl Voice<'_> {
    fn heard(&mut self, row: &Row) -> Option<()> {
        let name = format!("voice-{:03}", self.session);
        let event = row.event.as_str().unwrap_or_default();
        if LINE.archive.voice_ends.iter().any(|end| end == event) {
            self.session += usize::from(of(&mut self.found, &name).is_some());
            if event == "service_started" {
                self.scheduled = false;
            }
            return Some(());
        }
        if event == "schedule_due" {
            self.scheduled = row.action == "do";
        }
        if event == "recording_saved"
            && row.speaker == "jarvis"
            && let Some(wav) = self.wav("jarvis", &row.filename)
            && let Some(text) = of(&mut self.found, &name)
        {
            text.push_str(&wav);
        }
        let line = line(row, false, self.scheduled)?;
        if line.is_empty() {
            return Some(());
        }
        add(&mut self.found, &name, &line);
        if event == "request" {
            if let Some(wav) = self.wav("user", &row.input_recording) {
                add(&mut self.found, &name, &wav);
            }
            self.scheduled = false;
        }
        Some(())
    }

    /// The line that names a recording, when the archive has it.
    fn wav(&self, source: &str, file: &Value) -> Option<String> {
        let member = format!("audio/{source}/{}", file.as_str()?);
        let said = &LINE.archive.said[&format!("{source}_wav")];
        let said = || filled(said, &[("file", &format!("../{member}"))]) + "\n";
        self.members.contains(&member).then(said)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A full drive on which something is deleted: it refuses one write and takes the next.
    #[derive(Default)]
    struct FullForAMoment(usize);

    impl Write for FullForAMoment {
        fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
            self.0 += 1;
            match self.0 {
                2 => Err(ErrorKind::StorageFull.into()),
                _ => Ok(bytes.len()),
            }
        }

        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn an_archive_with_a_hole_is_never_whole() {
        let mut out = UntilItBreaks {
            out: BufWriter::with_capacity(1, FullForAMoment::default()),
            broke: false,
        };
        let written = [(); 4].map(|()| out.write(b"part").is_ok());
        assert_eq!(written, [true, false, true, true]);
        assert!(out.whole().is_none());
    }

    #[test]
    fn a_file_that_came_meanwhile_is_left_alone() -> io::Result<()> {
        let folder = tempfile::tempdir()?;
        let there = folder.path().join("a.zip");
        let file = unnamed(folder.path()).ok_or(ErrorKind::Unsupported)?;
        assert_eq!(fs::read_dir(folder.path())?.count(), 0);
        fs::write(&there, "of another")?;
        assert!(named(&file, there.to_str().unwrap_or_default()).is_none());
        assert_eq!(fs::read_to_string(&there)?, "of another");
        Ok(())
    }
}
