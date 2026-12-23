//! `jarvisctl archive`: the kept conversations and recordings in one private ZIP.
//!
//! The file has no name until it is whole, so nothing half written stays, however this ends. On a
//! drive that has no such files it has another name until then.

use std::{
    collections::HashSet,
    env,
    fs::{self, File, OpenOptions},
    io::{self, BufWriter, ErrorKind, IntoInnerError, Write},
    os::{
        fd::AsRawFd as _,
        unix::fs::{MetadataExt as _, OpenOptionsExt as _},
    },
    path::{Path, PathBuf},
    process,
};

use jarvis_services::{holds, reason, text_of, trouble};
use jarvis_settings::folders::pure;
use jiff::ZonedDateTime;
use rustix::{
    fs::{AtFlags, CWD, Dir, Mode, OFlags, RenameFlags, linkat, openat, renameat_with},
    io::Errno,
};
use serde::Deserialize;
use serde_json::{Map, Value};
use zip::{
    CompressionMethod, DateTime, ZipWriter,
    result::ZipError,
    write::{SimpleFileOptions, StreamWriter},
};

use crate::{
    agent,
    door::{self, Undone},
    journal,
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

/// Writes the archive and says what is in it.
pub fn answer(asked: &Asked, for_agent: bool, state: &Path) -> door::Done<String> {
    let destination = pure(asked.value("destination").unwrap_or_default());
    let exists = || Undone::wrong(&words("exists", &[("path", &destination)]));
    if fs::symlink_metadata(&destination).is_ok() {
        return Err(exists());
    }
    let input = match asked.value("--input-recordings") {
        Some(folder) => {
            let folder = PathBuf::from(pure(folder));
            if !folder.is_dir() {
                let folder = folder.to_string_lossy();
                let why = words("no_recordings", &[("folder", &folder)]);
                return Err(Undone::failed(&words("failed", &[("why", &why)])));
            }
            Some(folder)
        }
        None => env::var_os("JARVIS_DEBUG_AUDIO_DIR")
            .filter(|folder| !folder.is_empty())
            .map(PathBuf::from)
            .filter(|folder| folder.is_dir()),
    };
    match write(&destination, input.as_deref(), state) {
        Ok(Some(counts)) => Ok(said(&destination, counts, for_agent)),
        // It came while this was written.
        Ok(None) => Err(exists()),
        Err(Wrong(why)) => Err(Undone::failed(&words("failed", &[("why", &why)]))),
    }
}

/// Why there is no archive.
struct Wrong(String);

type Done<T> = Result<T, Wrong>;

impl From<io::Error> for Wrong {
    fn from(why: io::Error) -> Self {
        Self(reason(&why))
    }
}

impl From<ZipError> for Wrong {
    fn from(why: ZipError) -> Self {
        match why {
            ZipError::Io(why) => why.into(),
            other => Self(other.to_string()),
        }
    }
}

impl From<String> for Wrong {
    fn from(why: String) -> Self {
        Self(why)
    }
}

/// What went wrong with a file.
fn at(path: &Path) -> impl Fn(io::Error) -> Wrong {
    move |why| Wrong(trouble(&why, &path.to_string_lossy()))
}

fn words(name: &str, about: &[(&str, &str)]) -> String {
    filled(&LINE.archive.said[name], about)
}

/// Writes the archive and counts what is in it: the conversations, and the recordings of the user
/// and of Jarvis. `None` when something has its name by now.
fn write(destination: &str, input: Option<&Path>, state: &Path) -> Done<Option<[usize; 3]>> {
    let new = New::beside(Path::new(destination))?;
    let mut zip = ZipWriter::new_stream(UntilItBreaks {
        out: BufWriter::new(new.file.try_clone()?),
        broke: false,
    });

    let mut members = HashSet::new();
    let user = match input {
        Some(folder) => recordings(&mut zip, folder, "user", "utterance", &mut members)?,
        None => 0,
    };
    let recorded = state.join("recordings");
    let own = recordings(&mut zip, &recorded, "jarvis", "output", &mut members)?;
    let mut transcripts = chats(&state.join("chat-archive"))?;
    transcripts.append(&mut logged(state, &members)?);
    let now = options().last_modified_time(now().unwrap_or_default());
    for (name, text) in &transcripts {
        zip.start_file(format!("transcripts/{name}.txt"), now)?;
        zip.write_all(text.as_bytes())?;
    }
    zip.start_file("README.txt", now)?;
    zip.write_all(LINE.archive.readme.concat().as_bytes())?;
    zip.finish()?.into_inner().whole()?.sync_all()?;
    let is_named = new.named(destination)?;
    Ok(is_named.then_some([transcripts.len(), user, own]))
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
    let said = words("saved", &about);
    if journal::is_coloured() {
        format!("\x1b[36mnote\x1b[0m {said}\n")
    } else {
        format!("note {said}\n")
    }
}

/// A private file that is still being written.
struct New {
    file: File,
    /// What it is called until it is whole, on a drive that has no files without a name.
    until: Option<PathBuf>,
}

impl New {
    /// One for this place.
    fn beside(place: &Path) -> io::Result<Self> {
        let folder = place.parent().unwrap_or(Path::new(""));
        let folder = match folder.as_os_str().is_empty() {
            true => Path::new("."),
            false => folder,
        };
        let flags = OFlags::TMPFILE | OFlags::WRONLY | OFlags::CLOEXEC;
        match openat(CWD, folder, flags, Mode::RUSR | Mode::WUSR) {
            Ok(file) => Ok(Self {
                file: file.into(),
                until: None,
            }),
            Err(Errno::OPNOTSUPP | Errno::ISDIR | Errno::INVAL) => Self::hidden(folder),
            Err(why) => Err(why.into()),
        }
    }

    fn hidden(folder: &Path) -> io::Result<Self> {
        let path = folder.join(format!(".jarvis-archive-{}.part", process::id()));
        let options = &mut OpenOptions::new();
        let file = options
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)?;
        Ok(Self {
            file,
            until: Some(path),
        })
    }

    /// Gives the file its name. `false` when there is something of that name by now.
    fn named(self, place: &str) -> io::Result<bool> {
        let named = match &self.until {
            None => {
                let open = format!("/proc/self/fd/{}", self.file.as_raw_fd());
                linkat(CWD, open, CWD, place, AtFlags::SYMLINK_FOLLOW)
            }
            Some(until) => match renameat_with(CWD, until, CWD, place, RenameFlags::NOREPLACE) {
                // Not every drive can be asked for that.
                Err(Errno::INVAL) if fs::symlink_metadata(place).is_err() => {
                    renameat_with(CWD, until, CWD, place, RenameFlags::empty())
                }
                Err(Errno::INVAL) => Err(Errno::EXIST),
                named => named,
            },
        };
        match named {
            Err(Errno::EXIST) => Ok(false),
            named => Ok(named.map(|()| true)?),
        }
    }
}

impl Drop for New {
    fn drop(&mut self) {
        if let Some(until) = &self.until {
            let _ = fs::remove_file(until); // it is gone when it has its own name
        }
    }
}

/// A way out that takes everything once it broke. The archive writes its end when it is dropped,
/// and would say on the standard error that it could not.
struct UntilItBreaks<W: Write> {
    out: BufWriter<W>,
    broke: bool,
}

impl<W: Write> UntilItBreaks<W> {
    /// What was written to, if it took everything. One that took more after it broke has a hole.
    fn whole(self) -> io::Result<W> {
        let out = self.out.into_inner().map_err(IntoInnerError::into_error)?;
        match self.broke {
            false => Ok(out),
            true => Err(ErrorKind::WriteZero.into()),
        }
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
) -> Done<usize> {
    let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let path = folder;
    let folder = match openat(CWD, path, flags | OFlags::DIRECTORY, Mode::empty()) {
        Err(Errno::NOENT) => return Ok(0),
        folder => folder.map_err(|why| at(path)(why.into()))?,
    };
    let mut names = Vec::new();
    for file in Dir::read_from(&folder).map_err(io::Error::from)? {
        let file = file.map_err(io::Error::from)?;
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
        let path = path.join(&name);
        let mut file = match file {
            Err(Errno::NOENT) => continue,
            Err(Errno::LOOP) => return Err(Wrong(private::not_own(&path))),
            file => File::from(file.map_err(|why| at(&path)(why.into()))?),
        };
        if !private::is_own(&file.metadata()?) {
            return Err(Wrong(private::not_own(&path)));
        }
        let member = format!("audio/{source}/{name}");
        let options = options().last_modified_time(DateTime::default());
        zip.start_file(&member, options.large_file(true))?;
        io::copy(&mut file, zip)?;
        members.insert(member);
        copied += 1;
    }
    Ok(copied)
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

/// The events of a log. A line that is none was cut by a crash, or is being written.
fn rows(text: &str) -> impl Iterator<Item = Row> {
    let lines = text.split(agent::BREAKS);
    lines.filter_map(|line| Row::deserialize(&logs::read_line(line)?).ok())
}

/// The line for an event, empty when it is neither a request nor a reply.
fn line(row: &Row, in_chat: bool, scheduled: bool) -> String {
    let event = row.event.as_str().unwrap_or_default();
    if !matches!(event, "request" | "reply") {
        return String::new();
    }
    let (stamp, text) = (&*text_of(&row.ts), &*text_of(&row.text));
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
    said + "\n"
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

fn chats(folder: &Path) -> Done<Transcripts> {
    let mut found = Transcripts::new();
    for file in sessions(folder) {
        let session = file.strip_suffix(".json").unwrap_or_default();
        let text = private::read(&folder.join(&file), LONGEST)?.unwrap_or_default();
        let chat = match logs::read_line(&text) {
            Some(chat) => chat.into(),
            None if text.is_empty() => Value::Null,
            None => continue,
        };
        let of_first_version = match &chat["version"] {
            Value::Bool(first) => *first,
            version => version.as_f64() == Some(1.0),
        };
        let mut lines = String::new();
        if of_first_version {
            let log = chat["log"].as_array().into_iter().flatten();
            for row in log.filter(|row| row.is_object()) {
                if let Ok(row) = Row::deserialize(row) {
                    lines += &line(&row, true, false);
                }
            }
        } else {
            let log = folder.join(format!("{session}.log.jsonl"));
            for row in rows(&private::read(&log, LONGEST)?.unwrap_or_default()) {
                lines += &line(&row, true, false);
            }
        }
        if !lines.is_empty() {
            found.push((format!("chat-{session}"), lines));
        }
    }
    Ok(found)
}

/// The conversations in the audit log: those of other programs first, then the spoken ones.
fn logged(state: &Path, members: &HashSet<String>) -> Done<Transcripts> {
    let folder = state.join("acp-sessions");
    let mut kept = HashSet::new();
    for file in sessions(&folder) {
        // Each is read to see that it is the user's own.
        if file.starts_with("jarvis-")
            && private::read(&folder.join(&file), LONGEST)?.is_some()
            && let Some(name) = file.strip_suffix(".json")
        {
            kept.insert(name.to_owned());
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
            if row.via == "voice" {
                voice.heard(&row);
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
            let line = line(&row, false, false);
            if !line.is_empty() {
                add(&mut found, &name, &line);
            }
        }
    }
    found.append(&mut voice.found);
    Ok(found)
}

/// The texts of the audit logs, the oldest first. When one log takes the place of the next while
/// they are read, an entry could be there twice or not at all, so they are read again.
fn audit_logs(state: &Path) -> Done<Vec<String>> {
    let older = (1..=OLDER_LOGS).rev();
    let mut logs: Vec<_> = older
        .map(|number| state.join(format!("audit.jsonl.{number}")))
        .collect();
    logs.push(state.join("audit.jsonl"));
    let which = || -> Done<Vec<_>> {
        let each = logs.iter().map(|log| match fs::symlink_metadata(log) {
            Err(missing) if missing.kind() == ErrorKind::NotFound => Ok(None),
            Ok(found) => Ok(Some((found.dev(), found.ino()))),
            Err(why) => Err(at(log)(why)),
        });
        each.collect()
    };
    for _ in 0..3 {
        let before = which()?;
        let texts = logs.iter().map(|log| private::read(log, LONGEST));
        let texts = texts.map(|text| text.map(Option::unwrap_or_default));
        let texts: Result<Vec<_>, _> = texts.collect();
        if before == which()? {
            return Ok(texts?);
        }
    }
    Err(Wrong(words("rotating", &[])))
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
    fn heard(&mut self, row: &Row) {
        let name = format!("voice-{:03}", self.session);
        let event = row.event.as_str().unwrap_or_default();
        if LINE.archive.voice_ends.iter().any(|end| end == event) {
            self.session += usize::from(of(&mut self.found, &name).is_some());
            if event == "service_started" {
                self.scheduled = false;
            }
            return;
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
        let line = line(row, false, self.scheduled);
        if line.is_empty() {
            return;
        }
        add(&mut self.found, &name, &line);
        if event == "request" {
            if let Some(wav) = self.wav("user", &row.input_recording) {
                add(&mut self.found, &name, &wav);
            }
            self.scheduled = false;
        }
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
        assert!(out.whole().is_err());
    }

    #[test]
    fn a_file_that_came_meanwhile_is_left_alone() -> io::Result<()> {
        let folder = tempfile::tempdir()?;
        let there = folder.path().join("a.zip");
        let name = there.to_str().unwrap_or_default();
        let unnamed = New::beside(&there)?;
        assert_eq!(fs::read_dir(folder.path())?.count(), 0);
        // As on a drive that knows no file without a name.
        let hidden = New::hidden(folder.path())?;
        assert_eq!(fs::read_dir(folder.path())?.count(), 1);

        fs::write(&there, "of another")?;

        for new in [unnamed, hidden] {
            assert!(!new.named(name)?);
        }
        assert_eq!(fs::read_to_string(&there)?, "of another");
        assert_eq!(fs::read_dir(folder.path())?.count(), 1);
        fs::remove_file(&there)?;
        let mut hidden = New::hidden(folder.path())?;
        hidden.file.write_all(b"whole")?;
        assert!(hidden.named(name)?);
        assert_eq!(fs::read_to_string(&there)?, "whole");
        assert_eq!(fs::read_dir(folder.path())?.count(), 1);
        Ok(())
    }
}
