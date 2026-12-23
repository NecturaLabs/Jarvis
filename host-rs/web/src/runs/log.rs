//! The events of a run as they are made: each gets its number and goes into the run's file, from which
//! a run that a restart cut is read back. `webchat/runs.py` in Rust.

use std::{
    fs::File,
    io::{self, Write as _},
    os::unix::fs::OpenOptionsExt as _,
    path::{Path, PathBuf},
};

use bytes::Bytes;
use jarvis_contracts::{CHOICES, Json, LIMITS};
use jarvis_program::pyjson;
use rustix::fs::OFlags;
use serde_json::{Map, Value};

use super::{
    files,
    journal::{Journal, LIVE},
};

const LIMIT: Json = LIMITS.at("run");
/// How large the file gets. After that only the events that matter go in, as much again.
const LARGEST: usize = LIMIT.at("file_bytes").whole();
const FOR_ESSENTIAL: usize = LIMIT.at("essential_bytes").whole();
const ENDS: [&str; 3] = CHOICES.at("run_end").names();
const ESSENTIAL: [&str; 5] = CHOICES.at("run_essential").list();
/// How many numbers are set aside at once when an event does not go into the file.
const AHEAD: u64 = 255;
/// The start of a request's ID, which a page shows beside an error to find its logs.
const REFERENCE: usize = 8;

/// An event that was just made.
#[derive(Debug, PartialEq)]
pub struct Made {
    /// None for one that is not kept.
    pub seq: Option<u64>,
    pub line: Bytes,
}

/// Where a run's events are numbered and kept.
pub struct Log {
    request: String,
    file: Option<PathBuf>,
    limits: (usize, usize),
    out: Option<File>,
    written: usize,
    /// The last write failed and may have left a part of a line.
    is_torn: bool,
    /// The number of the last event.
    pub seq: u64,
    /// Up to here no number is used again after a crash, though the file does not have them all.
    set_aside: u64,
    /// How the run ended, once it did.
    pub ended: Option<&'static str>,
    /// Nothing is made any more.
    is_closed: bool,
}

impl Log {
    /// A run without events. One without a file is not gone on with after a restart.
    pub fn new(request: &str, file: Option<PathBuf>) -> Self {
        Self {
            request: request.to_owned(),
            file,
            limits: (LARGEST, FOR_ESSENTIAL),
            out: None,
            written: 0,
            is_torn: false,
            seq: 0,
            set_aside: 0,
            ended: None,
            is_closed: false,
        }
    }

    /// Reads back a run that was cut, and gives `keep` each event that its file has.
    pub fn restore(
        request: &str,
        file: PathBuf,
        mut keep: impl FnMut(u64, Bytes),
    ) -> io::Result<Self> {
        let mut log = Self::new(request, None);
        log.written = cut_short(&file)?;
        let before = std::fs::read_to_string(cursor(&file)).unwrap_or_default();
        log.seq = before.trim().parse().unwrap_or(0);
        if let Ok(events) = Journal::open(&file) {
            for (seq, line) in events {
                log.seq = log.seq.max(seq);
                keep(seq, line);
            }
        }
        log.file = Some(file);
        Ok(log)
    }

    /// Makes the next event. None once the run was cut or closed.
    pub fn make(&mut self, kind: &str, mut values: Map<String, Value>) -> Option<Made> {
        if self.is_closed {
            return None;
        }
        let mut kind = kind;
        if kind == "error" && !values.contains_key("reference") {
            let reference = self.request.get(..REFERENCE).unwrap_or(&self.request);
            values.insert("reference".to_owned(), reference.into());
        }
        let is_final = values.get("accepted") == Some(&Value::Bool(true));
        if kind == "draft" || kind == "text" && !is_final {
            // It has its number, but words that may still be replaced are told to nobody.
            kind = "progress";
            values = Map::new();
            values.insert("phase".to_owned(), "generating".into());
        }
        let is_live = LIVE.contains(&kind);
        let mut event = Map::new();
        event.insert("type".to_owned(), kind.into());
        if !is_live {
            self.seq += 1;
            event.insert("seq".to_owned(), self.seq.into());
        }
        event.extend(values);
        let line: Bytes = (pyjson::dumps_letters(&Value::Object(event)) + "\n").into();
        if is_live {
            return Some(Made { seq: None, line });
        }
        let end = ENDS.into_iter().find(|end| *end == kind);
        self.keep(
            &line,
            end.is_some(),
            ESSENTIAL.contains(&kind) || end.is_some(),
        );
        self.ended = self.ended.or(end);
        Some(Made {
            seq: Some(self.seq),
            line,
        })
    }

    fn keep(&mut self, line: &[u8], is_end: bool, is_essential: bool) {
        let Some(file) = &self.file else {
            return;
        };
        let room = self.limits.0 + if is_essential { self.limits.1 } else { 0 };
        if self.written + line.len() > room && !is_end {
            // The file may lack events, but a number is never used twice, even after a crash.
            if self.seq > self.set_aside {
                let end = self.seq + AHEAD;
                if files::write(&cursor(file), end.to_string().as_bytes()).is_ok() {
                    self.set_aside = end;
                }
            }
            return;
        }
        if self.out.is_none() {
            self.out = begin(file).ok();
        }
        let Some(out) = &mut self.out else {
            return;
        };
        if self.is_torn && out.set_len(self.written as u64).is_err() {
            return; // the next event would end that part of a line, and be lost with it
        }
        self.is_torn = out.write_all(line).is_err();
        if !self.is_torn {
            self.written += line.len();
        }
    }

    pub fn is_going(&self) -> bool {
        self.ended.is_none() && !self.is_closed
    }

    /// Makes no more events.
    pub fn close(&mut self) {
        self.is_closed = true;
        self.out = None;
    }

    /// The service restarts: the file stays, so that the next start goes on with the run.
    pub fn suspend(&mut self) {
        if let Some(file) = self.file.as_ref().filter(|_| self.set_aside > 0) {
            // What matters is kept: without it only numbers are left out.
            let _ = files::write(&cursor(file), self.seq.to_string().as_bytes());
        }
        self.close();
    }

    /// The request is over and its turn is saved: its file goes.
    pub fn remove(&mut self) {
        self.close();
        if let Some(file) = &self.file {
            for file in [file, &cursor(file)] {
                // One that stays is found at the next start, and goes then.
                let _ = files::remove(file);
            }
        }
    }
}

/// Where the last number is kept when the file does not have it.
fn cursor(file: &Path) -> PathBuf {
    file.with_extension("cursor")
}

fn begin(file: &Path) -> io::Result<File> {
    files::make(file.parent().unwrap_or(file))?;
    File::options()
        .append(true)
        .create(true)
        .mode(0o600)
        .open(file)
}

/// Takes off a last line that a crash left without its end. Returns how long the file is.
fn cut_short(file: &Path) -> io::Result<usize> {
    let no_link = OFlags::NOFOLLOW.bits().cast_signed();
    let opened = File::options()
        .read(true)
        .write(true)
        .custom_flags(no_link)
        .open(file);
    let kept = match opened {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(0),
        opened => opened?,
    };
    let mut whole = 0;
    let mut lines = io::BufReader::new(&kept);
    let mut line = Vec::new();
    while io::BufRead::read_until(&mut lines, b'\n', &mut line)? > 0 {
        if !line.ends_with(b"\n") {
            kept.set_len(whole as u64)?;
            break;
        }
        whole += line.len();
        line.clear();
    }
    Ok(whole)
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::PermissionsExt as _;

    use serde_json::json;

    use super::*;

    struct Folder(PathBuf);

    impl Folder {
        fn new() -> Self {
            let name = format!("jarvis-web-{}", crate::store::token().unwrap());
            Self(std::env::temp_dir().join(name))
        }

        fn file(&self) -> PathBuf {
            self.0.join("me/chat.request.ndjson")
        }

        fn log(&self) -> Log {
            Log::new("0123456789abcdef", Some(self.file()))
        }

        fn kept(&self) -> String {
            std::fs::read_to_string(self.file()).unwrap_or_default()
        }
    }

    impl Drop for Folder {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn values(values: &Value) -> Map<String, Value> {
        values.as_object().unwrap().clone()
    }

    fn make(log: &mut Log, kind: &str, with: &Value) -> String {
        let made = log.make(kind, values(with)).unwrap();
        String::from_utf8(made.line.into()).unwrap()
    }

    #[test]
    fn events_are_numbered_and_kept_as_the_page_gets_them() {
        let folder = Folder::new();
        let mut log = folder.log();
        let started = make(&mut log, "started", &json!({"title": "Grüße"}));
        assert_eq!(
            started,
            "{\"type\": \"started\", \"seq\": 1, \"title\": \"Grüße\"}\n"
        );
        let audio = log
            .make("audio", values(&json!({"seq": 7, "data": "AAAA"})))
            .unwrap();
        assert_eq!(audio.seq, None);
        assert_eq!(
            audio.line,
            "{\"type\": \"audio\", \"seq\": 7, \"data\": \"AAAA\"}\n"
        );
        let hidden = "{\"type\": \"progress\", \"seq\": 2, \"phase\": \"generating\"}\n";
        assert_eq!(make(&mut log, "text", &json!({"text": "secret"})), hidden);
        let said = make(&mut log, "text", &json!({"text": "said", "accepted": true}));
        assert!(said.contains("said") && log.is_going());
        let failed = make(&mut log, "error", &json!({"error": "No"}));
        assert!(failed.ends_with("\"error\": \"No\", \"reference\": \"01234567\"}\n"));
        assert_eq!((log.ended, log.is_going()), (Some("error"), false));
        make(&mut log, "done", &json!({}));
        assert_eq!(log.ended, Some("error")); // the first end counts
        log.close();
        assert_eq!(log.make("done", Map::new()), None);
        assert_eq!(folder.kept().lines().count(), 5);
        assert!(folder.kept().starts_with(&started));
        let mode = |path: &Path| std::fs::metadata(path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode(&folder.file()), 0o600);
        assert_eq!(mode(folder.file().parent().unwrap()), 0o700);
        log.remove();
        assert!(!folder.file().exists());
    }

    #[test]
    fn a_run_goes_on_after_a_crash_in_the_middle_of_a_line() {
        let folder = Folder::new();
        let mut log = folder.log();
        for at in 1..4 {
            make(&mut log, "todos", &json!({"at": at}));
        }
        drop(log);
        let whole = folder.kept();
        std::fs::write(folder.file(), whole.clone() + "{\"type\": \"to").unwrap();
        let mut found = Vec::new();
        let mut log =
            Log::restore("r", folder.file(), |seq, line| found.push((seq, line))).unwrap();
        assert_eq!(folder.kept(), whole);
        let seqs: Vec<_> = found.iter().map(|(seq, _)| *seq).collect();
        assert_eq!(seqs, [1, 2, 3]);
        assert_eq!(log.written, whole.len());
        assert!(make(&mut log, "resumed", &json!({})).contains("\"seq\": 4"));
        assert_eq!(folder.kept().lines().count(), 4);
        let empty = Log::restore("r", folder.0.join("none.ndjson"), |_, _| panic!()).unwrap();
        assert_eq!((empty.seq, empty.written), (0, 0));
    }

    #[test]
    fn a_line_that_a_full_disk_broke_costs_only_itself() {
        let folder = Folder::new();
        let mut log = folder.log();
        make(&mut log, "todos", &json!({"at": 1}));
        let whole = folder.kept();
        std::fs::write(folder.file(), whole.clone() + "{\"type\": \"to").unwrap();
        log.is_torn = true; // as the write that left this would have said
        let next = make(&mut log, "todos", &json!({"at": 3}));
        assert_eq!(folder.kept(), whole + &next);
        assert!(!log.is_torn);
        log.out = File::options().write(true).open("/dev/full").ok();
        make(&mut log, "todos", &json!({"at": 4}));
        assert!(log.is_torn);
        assert_eq!(log.written, folder.kept().len());
    }

    #[test]
    fn a_full_file_takes_only_what_matters_and_no_number_comes_twice() {
        let folder = Folder::new();
        let mut log = folder.log();
        log.limits = (200, 200);
        let long = json!({"words": "x".repeat(100)});
        make(&mut log, "step", &long);
        make(&mut log, "step", &long); // too much
        make(&mut log, "todos", &long);
        make(&mut log, "todos", &long); // too much, also of these
        assert_eq!(folder.kept().lines().count(), 2);
        let restored = Log::restore("r", folder.file(), |_, _| ()).unwrap();
        assert_eq!(restored.seq, 2 + AHEAD);
        log.suspend(); // it says where it stopped
        let mut log = Log::restore("r", folder.file(), |_, _| ()).unwrap();
        assert_eq!(log.seq, 4);
        log.limits = (0, 0);
        assert!(make(&mut log, "done", &long).contains("\"seq\": 5")); // the end always goes in
        assert_eq!(folder.kept().lines().count(), 3);
        log.remove();
        assert!(!folder.file().exists() && !cursor(&folder.file()).exists());
    }

    #[test]
    fn a_run_without_a_file_leaves_nothing() {
        let mut log = Log::new("r", None);
        assert_eq!(
            make(&mut log, "done", &json!({})),
            "{\"type\": \"done\", \"seq\": 1}\n"
        );
        log.suspend();
        log.remove();
    }
}
