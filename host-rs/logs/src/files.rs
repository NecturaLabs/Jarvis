//! The files of one process, by day and size, and the clean-up of everybody's.

use std::{
    collections::{HashMap, HashSet},
    fs::{self, File},
    io::{self, ErrorKind, Write as _},
    os::unix::fs::MetadataExt as _,
    path::{Path, PathBuf},
    process,
};

use jarvis_program::pyjson;
use jarvis_system::folder::private_folder;
use jiff::{ZonedDateTime, civil::Date};
use rustix::fs::{CWD, Mode, OFlags, openat};
use serde_json::{Value, json};

use crate::{
    ENDING, FILES, Rules, SAID,
    line::{Line, stamp},
};

/// How many files may begin in one second.
const MOST: usize = FILES.at("most_in_a_second").whole();
/// One account may fill this part of all files in a day, in one process.
const SHARE: u64 = FILES.at("account_share").whole() as u64;
/// Past so many times the limit, today's files take only warnings and errors, or nothing.
const FULL: u64 = FILES.at("full_times").whole() as u64;
const OVER_FULL: u64 = FILES.at("over_full_times").whole() as u64;
const WARNING: u8 = 30;
/// Worse than any level.
const NOTHING: u8 = u8::MAX;

/// What a program is called in the names of files.
pub fn plain_name(process: &str) -> String {
    let fits = |letter: &char| letter.is_ascii_alphanumeric() || matches!(letter, '_' | '-');
    let mut name = String::new();
    for letter in process.chars() {
        if fits(&letter) {
            name.push(letter);
        } else if !name.ends_with('\0') {
            name.push('\0'); // one `-` for all that stand together
        }
    }
    let name = name.replace('\0', "-");
    match name.trim_matches('-') {
        "" => FILES.at("no_name").words().to_owned(),
        name => name.to_owned(),
    }
}

/// Whether a folder has the name of a day, as `2026-12-23`.
pub fn is_day(name: &str) -> bool {
    let fits = |(at, byte): (usize, u8)| match at {
        4 | 7 => byte == b'-',
        _ => byte.is_ascii_digit(),
    };
    name.len() == 10 && name.bytes().enumerate().all(fits)
}

pub struct Files {
    root: PathBuf,
    name: String,
    rules: Rules,
    file: Option<File>,
    /// The day of the open file, which only goes forward.
    day: Option<Date>,
    size: u64,
    /// What is still written now that the files passed the limit.
    least: u8,
    /// The bytes each account's requests wrote today.
    shares: HashMap<String, u64>,
    /// Those whose share is full.
    filled: HashSet<String>,
    /// Lines that no line has told of yet.
    lost: u64,
    failing: bool,
}

impl Files {
    pub fn new(root: PathBuf, name: &str, rules: Rules) -> Self {
        Self {
            root,
            name: name.to_owned(),
            rules,
            file: None,
            day: None,
            size: 0,
            least: 0,
            shares: HashMap::new(),
            filled: HashSet::new(),
            lost: 0,
            failing: false,
        }
    }

    pub fn lost(&mut self, lines: u64) {
        self.lost += lines;
    }

    /// Writes a line. When the disk fails, that is said once on the standard error.
    pub fn put(&mut self, mut line: Line) {
        let dropped = line.dropped();
        if self.lost > 0 {
            line.say_dropped(self.lost + dropped);
        }
        let (at, level, whose) = (line.at.clone(), line.level, line.whose.take());
        let written = self.write(&at, level, whose.as_deref(), line.text().as_bytes());
        match written {
            Ok(is_written) => {
                self.failing = false;
                if is_written {
                    self.lost = 0;
                }
            }
            Err(error) => {
                self.lost += dropped + 1;
                // A full disk may have room again, and a new file for each line would fill a folder.
                let is_full = matches!(
                    error.kind(),
                    ErrorKind::StorageFull | ErrorKind::QuotaExceeded
                );
                if !is_full {
                    self.file = None;
                }
                if !self.failing {
                    self.failing = true;
                    let folder = self.root.display().to_string();
                    let said = SAID.at("not_written").words().replace("{folder}", &folder);
                    let said = said.replace("{error}", &error.to_string());
                    let _ = writeln!(io::stderr(), "{said}");
                }
            }
        }
    }

    /// Whether it was written: past a limit it is not.
    fn write(
        &mut self,
        at: &ZonedDateTime,
        level: u8,
        whose: Option<&str>,
        data: &[u8],
    ) -> io::Result<bool> {
        // A line of the day before, another thread's, stays in the open file.
        let day = self.day.map_or(at.date(), |day| day.max(at.date()));
        let size = data.len() as u64;
        let is_full = self.size > 0 && self.size + size > self.rules.file_bytes;
        // Whoever deletes the logs deletes the open file, too, and what goes there is lost.
        let is_there = |file: &File| file.metadata().is_ok_and(|file| file.nlink() > 0);
        if self.day != Some(day) || is_full || !self.file.as_ref().is_some_and(is_there) {
            self.roll(at, day)?;
        }
        if level < self.least {
            return Ok(false);
        }
        if let Some(whose) = whose
            && !self.fits(whose, level, size)?
        {
            return Ok(false);
        }
        self.append(data)?;
        self.size += size;
        Ok(true)
    }

    /// Whether the requests of an account may write so much more today. Past its share they write only
    /// warnings and errors, and past twice the share nothing, so that nobody pushes out the lines of
    /// others.
    fn fits(&mut self, whose: &str, level: u8, size: u64) -> io::Result<bool> {
        let share = self.rules.total_bytes / SHARE;
        let written = self.shares.get(whose).copied().unwrap_or(0) + size;
        if written > share && !self.filled.contains(whose) {
            self.filled.insert(whose.to_owned());
            self.say_full(SAID.at("account_full").words(), Some(whose))?;
        }
        let most = if level >= WARNING { 2 * share } else { share };
        if written > most {
            return Ok(false);
        }
        self.shares.insert(whose.to_owned(), written);
        Ok(true)
    }

    /// Goes on in a new file, and removes what is too old or too much.
    fn roll(&mut self, at: &ZonedDateTime, day: Date) -> io::Result<()> {
        self.file = None;
        if self.day != Some(day) {
            self.shares.clear();
            self.filled.clear();
        }
        self.file = Some(self.begin(at, day)?);
        self.day = Some(day);
        self.size = 0;
        prune(&self.root, self.rules.keep_days, day);
        let total = shrink(&self.root, self.rules.total_bytes, day);
        self.least = match total {
            _ if total >= OVER_FULL * self.rules.total_bytes => NOTHING,
            _ if total >= FULL * self.rules.total_bytes => WARNING,
            _ => 0,
        };
        if self.least > 0 {
            self.say_full(SAID.at("day_full").words(), None)?;
        }
        Ok(())
    }

    /// Makes a file that nobody else has.
    fn begin(&self, at: &ZonedDateTime, day: Date) -> io::Result<File> {
        let folder = self.root.join(day.to_string());
        let time = at.strftime("%H-%M-%S").to_string();
        let flags = OFlags::WRONLY
            | OFlags::CREATE
            | OFlags::EXCL
            | OFlags::APPEND
            | OFlags::NOFOLLOW
            | OFlags::CLOEXEC;
        private_folder(&self.root)?;
        private_folder(&folder)?;
        // The name of a later one of the same second sorts after the first.
        for number in 0..MOST {
            let number = match number {
                0 => String::new(),
                _ => format!(".{number:03}"),
            };
            let path = folder.join(format!("{time}{number}-{}{ENDING}", self.name));
            let open = || openat(CWD, &path, flags, Mode::from_raw_mode(0o600));
            let made = open().map_err(io::Error::from).or_else(|error| {
                if error.kind() != ErrorKind::NotFound {
                    return Err(error);
                }
                // Another program removed the empty folder a moment ago.
                private_folder(&folder)?;
                Ok(open()?)
            });
            match made {
                Err(error) if error.kind() == ErrorKind::AlreadyExists => {}
                made => return made.map(File::from),
            }
        }
        Err(io::Error::from(ErrorKind::AlreadyExists))
    }

    fn say_full(&mut self, words: &str, whose: Option<&str>) -> io::Result<()> {
        let mut said = json!({
            "ts": stamp(&ZonedDateTime::now()),
            "level": "WARNING",
            "msg": words,
            "process": self.name,
            "pid": process::id(),
            "event": "logs.full",
        });
        if let Some(account) = whose.filter(|whose| !whose.contains('/')) {
            said["account"] = Value::from(account);
        }
        self.append((pyjson::dumps(&said) + "\n").as_bytes())
    }

    /// Adds a whole line to the open file, or nothing.
    fn append(&mut self, data: &[u8]) -> io::Result<()> {
        let Some(file) = &mut self.file else {
            return Err(ErrorKind::NotFound.into());
        };
        let mut rest = data;
        while !rest.is_empty() {
            let error = match file.write(rest) {
                Ok(0) => ErrorKind::WriteZero.into(),
                Ok(written) => {
                    rest = &rest[written..];
                    continue;
                }
                Err(error) if error.kind() == ErrorKind::Interrupted => continue,
                Err(error) => error,
            };
            // Only this process writes here, so what is last is the part of this line.
            let part = (data.len() - rest.len()) as u64;
            if part > 0
                && let Ok(now) = file.metadata()
            {
                let _ = file.set_len(now.len() - part);
            }
            return Err(error);
        }
        Ok(())
    }
}

/// The folders of days in `root`, the oldest first, with their names. No link is one.
fn days(root: &Path) -> Vec<(String, PathBuf)> {
    let found = fs::read_dir(root).into_iter().flatten().flatten();
    let folders = found.filter(|entry| entry.file_type().is_ok_and(|kind| kind.is_dir()));
    let mut days: Vec<_> = folders
        .filter_map(|entry| Some((entry.file_name().into_string().ok()?, entry.path())))
        .filter(|(name, _)| is_day(name))
        .collect();
    days.sort();
    days
}

/// Deletes the folders of days that are `keep_days` or more before `today`.
pub fn prune(root: &Path, keep_days: i64, today: Date) {
    for (name, folder) in days(root) {
        let age = name
            .parse::<Date>()
            .map(|day| today.duration_since(day).as_hours() / 24);
        if age.is_ok_and(|days| days >= keep_days) {
            let _ = fs::remove_dir_all(folder); // it does not follow links
        }
    }
}

/// Deletes the oldest files until all take `most` bytes or less, but none of today's. Returns the
/// bytes that are left.
pub fn shrink(root: &Path, most: u64, today: Date) -> u64 {
    let mut files = Vec::new();
    for (day, folder) in days(root) {
        let entries = fs::read_dir(folder).into_iter().flatten().flatten();
        let mut inside: Vec<_> = entries
            .filter_map(|entry| Some((day.clone(), entry.path(), entry.metadata().ok()?.len())))
            .collect();
        inside.sort();
        files.extend(inside);
    }
    let mut total = files.iter().map(|(_, _, size)| size).sum();
    let today = today.to_string();
    for (day, path, size) in files {
        if total <= most || day == today {
            break;
        }
        if fs::remove_file(&path).is_ok() {
            total -= size;
            if let Some(folder) = path.parent() {
                let _ = fs::remove_dir(folder); // once it is empty
            }
        }
    }
    total
}
