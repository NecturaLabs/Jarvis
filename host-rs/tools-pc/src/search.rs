//! Looks for text, or for files by name, in a folder and below it.
//!
//! Every folder is opened by name from the one it is in, following no link, and every name is judged
//! by the rules for reading before anything of it is shown: what is shut is passed over unseen.

use std::{
    borrow::Cow,
    collections::BTreeSet,
    ffi::OsStr,
    fs::File,
    io::Read as _,
    os::{
        fd::{AsFd, OwnedFd},
        unix::fs::MetadataExt as _,
    },
    path::Path,
    time::{Duration, Instant},
};

use jarvis_system::{
    file::{is_swapped, open_folder},
    scope::Stop,
};
use jarvis_tools_web::text::{cut, is_printable, is_space};
use rustix::{
    fs::{FileType, Mode, OFlags, openat},
    io::Errno,
};
use serde::Deserialize;

use crate::{
    apart::{Apart, Hits, Limit},
    boundary::inside,
    facts::{FILES, say},
    failed::Failed,
    files::{Files, bytes, entries, itself, kind},
    found::{Entry, Found, Row, matches, size},
    log,
    names::{Pattern, folded, text},
    pattern,
    plaintext::has_zero,
};

/// Characters of the pattern that the heading repeats.
const PATTERN_SHOWN: usize = 60;
/// Room kept for the notes.
const NOTES: i64 = 60;
/// Between lines of a file that do not follow each other.
const GAP: &str = "--";

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Show {
    #[default]
    Content,
    Files,
    Count,
}

#[derive(Debug, Deserialize)]
pub struct Search {
    path: String,
    #[serde(default)]
    pattern: String,
    #[serde(default)]
    glob: String,
    #[serde(default)]
    mode: Show,
    #[serde(default)]
    regex: bool,
    #[serde(default)]
    case_insensitive: bool,
    #[serde(default)]
    context: usize,
    limit: Option<usize>,
}

/// What ends a search before everything was looked at.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum End {
    /// As many matches as asked for.
    More,
    Files,
    Bytes,
    Time,
}

/// What looks through the lines of a file.
enum Matcher {
    Plain(regex::Regex),
    Pattern(Apart),
}

struct Scan<'a> {
    files: &'a Files,
    asked: &'a Search,
    limit: Limit<'a>,
    /// Nothing when only names are looked for.
    matcher: Option<Matcher>,
    glob: Option<Pattern>,
    /// The filter names folders too.
    by_path: bool,
    most: usize,
    /// How many files were looked at, how many of them were too large, and the bytes that were read.
    seen: usize,
    too_big: usize,
    read: u64,
    /// Lines that took too long to check.
    too_slow: usize,
    /// Lines that match, or files in the other modes.
    hits: usize,
    matched_files: usize,
    rows: Vec<Row>,
    incomplete: bool,
}

impl Files {
    /// Looks through a folder, or one file. Nobody waits any more once `stop` is set. `program` is the
    /// one that has [`crate::apart::run`] as its command for regular expressions.
    pub fn search(&self, asked: &Search, program: &Path, stop: &Stop) -> Result<Found, Failed> {
        let glob = asked.glob.trim_matches(is_space);
        if glob.starts_with('/') || glob.contains('\0') || glob.split('/').any(|name| name == "..")
        {
            return Err(Failed::new(say("searched", "bad_glob", &[])));
        }
        if asked.pattern.is_empty() && glob.is_empty() {
            return Err(Failed::new(say("searched", "nothing_asked", &[])));
        }
        let limits = &self.limits;
        let limit = Limit {
            until: Instant::now() + Duration::from_secs_f64(limits.search_s),
            stop,
        };
        let fold = asked.case_insensitive;
        let matcher = match (&*asked.pattern, asked.regex) {
            ("", _) => None,
            (text, false) => Some(Matcher::Plain(pattern::plain(text, fold)?)),
            (pattern, true) => {
                let apart = Apart::start(program, pattern, fold, limit);
                let apart = apart.map_err(|_| {
                    log::failed("match", "gone");
                    Failed::new(say("searched", "no_matcher", &[]))
                })?;
                Some(Matcher::Pattern(apart?))
            }
        };
        let path = self.boundary.readable(&asked.path, true)?;
        let shown = self.boundary.show(&path);
        let no = |why: &str| Failed::new(say("searched", why, &[("path", &shown)]));
        if !path.exists() {
            return Err(no("missing"));
        }
        let most = asked.limit.unwrap_or(limits.search_shown);
        let mut scan = Scan {
            files: self,
            asked,
            limit,
            matcher,
            glob: (!glob.is_empty()).then(|| Pattern::folded(glob)),
            by_path: glob.contains('/'),
            most: most.clamp(1, limits.search_most),
            seen: 0,
            too_big: 0,
            read: 0,
            too_slow: 0,
            hits: 0,
            matched_files: 0,
            rows: Vec::new(),
            incomplete: false,
        };
        let whole = path.is_dir();
        let within = if whole { Some(&*path) } else { path.parent() };
        let folder = open_folder(within.unwrap_or(&path)).map_err(|error| {
            log::error("search", error);
            let changed = is_swapped(error) || error == Errno::NOENT;
            no(if changed { "swapped" } else { "unopened" })
        })?;
        let ended = if whole {
            scan.walk(&folder, &path, "", 0)
        } else if self.is_shut(&path, false) {
            Ok(())
        } else {
            let name = path.file_name().unwrap_or_default();
            scan.look(&folder, name, &path, &text(name))
        };
        let mut found = scan.found(&shown, &snippet(glob, 0), ended.err());
        found.report = text(path.as_os_str());
        Ok(found)
    }

    /// Whether not even the name of something found on the way may be shown.
    fn is_shut(&self, path: &Path, folder: bool) -> bool {
        !inside(path, &self.boundary.read_roots)
            || self.boundary.is_secret(path)
            || self.boundary.is_hidden(path, folder)
    }
}

impl Scan<'_> {
    fn tick(&self) -> Result<(), End> {
        if self.limit.is_over() {
            Err(End::Time)
        } else {
            Ok(())
        }
    }

    /// Looks at what is in an open folder, then in the folders in it. Links are passed over, wherever
    /// they lead.
    fn walk(
        &mut self,
        open: &OwnedFd,
        folder: &Path,
        below: &str,
        depth: usize,
    ) -> Result<(), End> {
        let Ok((found, more)) = entries(open, self.files.limits.scanned) else {
            self.incomplete = true;
            return Ok(());
        };
        self.incomplete |= more;
        let mut found: Vec<_> = found
            .into_iter()
            .map(|(name, kind)| (folded(&text(&name)), name, kind))
            .collect();
        found.sort_by(|a, b| a.0.cmp(&b.0));
        for (_, name, mut what) in found {
            self.tick()?;
            if what == FileType::Unknown {
                let Ok(found) = itself(open, &name) else {
                    self.incomplete = true;
                    continue;
                };
                what = kind(&found);
            }
            let path = folder.join(&name);
            let is_folder = what == FileType::Directory;
            if !(is_folder || what == FileType::RegularFile) || self.files.is_shut(&path, is_folder)
            {
                continue;
            }
            let said = text(&name);
            if !is_folder {
                self.look(open, &name, &path, &format!("{below}{said}"))?;
                continue;
            }
            let mut skipped = FILES.names.version_control.iter().chain(&FILES.skipped);
            if skipped.any(|name| *name == said) || depth >= self.files.limits.search_depth {
                self.incomplete = true;
                continue;
            }
            let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
            match openat(open, &*name, flags, Mode::empty()) {
                Ok(inner) => self.walk(&inner, &path, &format!("{below}{said}/"), depth + 1)?,
                Err(_) => self.incomplete = true,
            }
        }
        Ok(())
    }

    /// Looks at one file, `below` the folder that is searched.
    fn look(
        &mut self,
        folder: &OwnedFd,
        name: &OsStr,
        path: &Path,
        below: &str,
    ) -> Result<(), End> {
        if let Some(glob) = &self.glob {
            let name = if self.by_path {
                below.to_owned()
            } else {
                text(name)
            };
            if !glob.matches(&folded(&name)) {
                return Ok(());
            }
        }
        self.seen += 1;
        if self.seen > self.files.limits.search_files {
            return Err(End::Files);
        }
        let shown = self.files.boundary.show(path);
        let entry = self.files.entry(path, "search_files", &shown);
        if self.matcher.is_none() {
            return self.hit_file(entry, "");
        }
        let Some(data) = self.slurp(folder, name, path)? else {
            return Ok(());
        };
        let data = String::from_utf8_lossy(&data);
        let mut lines: Vec<&str> = data.split('\n').collect();
        lines.pop_if(|last| last.is_empty());
        let Hits { hits, too_slow } = self.matching(&data, &lines)?;
        self.too_slow += too_slow;
        if hits.is_empty() {
            return Ok(());
        }
        match self.asked.mode {
            Show::Content => self.hit_lines(&entry, &lines, hits),
            Show::Files => self.hit_file(entry, ""),
            Show::Count => self.hit_file(entry, &format!(": {}", hits.len())),
        }
    }

    /// A text file's bytes, or nothing for one that is not searched.
    fn slurp(
        &mut self,
        folder: impl AsFd,
        name: &OsStr,
        path: &Path,
    ) -> Result<Option<Vec<u8>>, End> {
        let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
        let Ok(file) = openat(folder, name, flags, Mode::empty()).map(File::from) else {
            return Ok(None);
        };
        let Ok(found) = file.metadata() else {
            return Ok(None);
        };
        if !found.is_file() || (found.nlink() > 1 && self.files.single(path)) {
            return Ok(None);
        }
        let limits = &self.files.limits;
        if found.len() > limits.search_file_bytes {
            self.too_big += 1;
            return Ok(None);
        }
        if self.read + found.len() > limits.search_bytes {
            return Err(End::Bytes);
        }
        let mut data = Vec::new();
        let read = file
            .take(limits.search_file_bytes + 1)
            .read_to_end(&mut data);
        if read.is_err() {
            return Ok(None);
        }
        if data.len() as u64 > limits.search_file_bytes {
            self.too_big += 1; // it grew since
            return Ok(None);
        }
        self.read += data.len() as u64;
        Ok((!has_zero(&data)).then_some(data))
    }

    /// The lines that match: all of them, or as many as can be shown and one more.
    fn matching(&mut self, data: &str, lines: &[&str]) -> Result<Hits, End> {
        self.tick()?;
        let (width, limit) = (self.files.limits.match_width, self.limit);
        let most = match self.asked.mode {
            Show::Content => self.most - self.hits + 1,
            Show::Files => 1,
            Show::Count => usize::MAX,
        };
        let mut found = Hits::default();
        match &mut self.matcher {
            None => {}
            Some(Matcher::Pattern(apart)) => {
                let cut = |line: &&str| line.chars().take(width).collect();
                let lines = lines.iter().map(cut).collect();
                found = apart.matching(lines, most, limit).map_err(|_| End::Time)?;
            }
            Some(Matcher::Plain(plain)) if plain.is_match(data) => {
                for (number, line) in lines.iter().enumerate() {
                    if number % 2000 == 0 && limit.is_over() {
                        return Err(End::Time);
                    }
                    if let Some(at) = plain.find(line) {
                        let at = line[..at.start()].chars().count();
                        found.hits.push((number, at));
                    }
                    if found.hits.len() == most {
                        break;
                    }
                }
            }
            Some(Matcher::Plain(_)) => {}
        }
        Ok(found)
    }

    fn hit_file(&mut self, entry: Entry, count: &str) -> Result<(), End> {
        if self.hits >= self.most {
            return Err(End::More);
        }
        self.hits += 1;
        self.matched_files += 1;
        self.rows.push(Row {
            text: format!("{}{count}", entry.spelling),
            entry: Some(entry),
            prose: String::new(),
        });
        Ok(())
    }

    /// Adds the lines that match with those around them, as many as may still be shown.
    fn hit_lines(
        &mut self,
        entry: &Entry,
        lines: &[&str],
        mut hits: Vec<(usize, usize)>,
    ) -> Result<(), End> {
        let room = self.most - self.hits;
        let over = hits.len() > room;
        hits.truncate(room);
        if !hits.is_empty() {
            let around = self.asked.context;
            let near = |(line, _): &(usize, usize)| {
                line.saturating_sub(around)..(line + around + 1).min(lines.len())
            };
            let shown: BTreeSet<usize> = hits.iter().flat_map(near).collect();
            let gap = Row {
                text: GAP.to_owned(),
                entry: None,
                prose: String::new(),
            };
            if around > 0 && !self.rows.is_empty() {
                self.rows.push(gap.clone());
            }
            let mut before = None;
            for line in shown {
                if before.is_some_and(|before| line != before + 1) {
                    self.rows.push(gap.clone());
                }
                before = Some(line);
                let hit = hits.iter().find(|hit| hit.0 == line);
                let mark = if hit.is_some() { ':' } else { '-' };
                let prose = snippet(lines[line], hit.map_or(0, |hit| hit.1));
                self.rows.push(Row {
                    text: format!("{}{mark}{}{mark} {prose}", entry.spelling, line + 1),
                    entry: Some(entry.clone()),
                    prose,
                });
            }
            self.hits += hits.len();
            self.matched_files += 1;
        }
        if over { Err(End::More) } else { Ok(()) }
    }

    /// The result, with what was left out and why.
    fn found(self, shown: &str, glob: &str, ended: Option<End>) -> Found {
        let limits = &self.files.limits;
        let looked_for = cut(snippet(&self.asked.pattern, 0), PATTERN_SHOWN);
        let by_name = self.matcher.is_none();
        let (seen, hits) = (count(self.seen, "file"), count(self.hits, "file"));
        let looked = say("searched", "looked", &[("files", &seen)]);
        let with = [("pattern", &*looked_for), ("glob", glob), ("path", shown)];
        let place = say("searched", if by_name { "names" } else { "pattern" }, &with);
        let lines = count(self.hits, "matching line");
        let mut with = vec![
            ("where", &*place),
            ("looked", &looked),
            ("files", &hits),
            ("lines", &lines),
            ("glob", glob),
            ("path", shown),
        ];
        let files = count(self.matched_files, "file");
        let which = match self.asked.mode {
            _ if self.rows.is_empty() => "none",
            _ if by_name => "files_named",
            Show::Content => {
                with[2].1 = &files;
                "lines"
            }
            Show::Count => "counts_for",
            Show::Files => "files_for",
        };
        let head = say("searched", which, &with);
        let mut notes = Vec::new();
        let why = match ended {
            None => "",
            Some(End::More) => {
                notes.push(say("searched", "more", &[]));
                ""
            }
            Some(End::Files) => "stop_files",
            Some(End::Bytes) => "stop_bytes",
            Some(End::Time) => "stop_time",
        };
        if !why.is_empty() {
            let with = [
                ("count", &*limits.search_files.to_string()),
                ("size", &bytes(limits.search_bytes)),
                ("seconds", &limits.search_s.to_string()),
            ];
            let why = say("searched", why, &with);
            notes.push(say("searched", "stopped", &[("why", &why)]));
        }
        if self.too_big > 0 {
            let files = count(self.too_big, "file");
            notes.push(say("searched", "too_big", &[("files", &files)]));
        }
        if self.too_slow > 0 {
            let lines = count(self.too_slow, "line");
            notes.push(say("searched", "too_slow", &[("lines", &lines)]));
        }
        let room = self.files.room(shown) - size(&head) - NOTES;
        matches(
            head,
            self.rows,
            room.max(limits.least_room),
            notes,
            self.incomplete || self.too_slow > 0,
        )
    }
}

/// 1 file, 3 files.
fn count(number: usize, noun: &str) -> String {
    let end = if number == 1 { "" } else { "s" };
    format!("{number} {noun}{end}")
}

/// A line to show. Of a long one, the part around character `at`.
fn snippet(line: &str, at: usize) -> String {
    let line = line.trim_end_matches('\r');
    let width = FILES.limits.snippet;
    let mut shown = Cow::from(line);
    if line.chars().count() > width {
        let from = at.saturating_sub(width / 3);
        let part: String = line.chars().skip(from).take(width).collect();
        shown = format!("{}{part}…", if from > 0 { "…" } else { "" }).into();
    }
    let marked = |c| match c {
        '\t' => ' ',
        c if is_printable(c) => c,
        _ => '\u{fffd}',
    };
    shown.chars().map(marked).collect()
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::{fs, os::unix::fs::symlink, thread};

    use serde_json::{Value, json};

    use super::*;
    use crate::home::{Home, asked};

    fn search(files: &Files, args: Value) -> Found {
        files
            .search(&asked(args), Path::new(""), &Stop::default())
            .unwrap()
    }

    /// While a program puts links in the place of a folder and a file and takes them back.
    #[test]
    fn what_is_swapped_for_a_link_during_a_search_is_not_followed() {
        let home = Home::new();
        home.put("notes/a.md", "my needle\n");
        let away = home.swap("notes");
        let notes = home.at("notes");
        let (spare, file) = (home.at("notes.away"), home.at("b.md"));
        let over = Stop::default();
        thread::scope(|scope| {
            scope.spawn(|| {
                while !over.is_set() {
                    fs::remove_file(&notes).unwrap();
                    fs::rename(&spare, &notes).unwrap();
                    fs::write(&file, "my needle\n").unwrap();
                    fs::rename(&notes, &spare).unwrap();
                    symlink(&away, &notes).unwrap();
                    fs::remove_file(&file).unwrap();
                    symlink(away.join("a.md"), &file).unwrap();
                    fs::remove_file(&file).unwrap();
                }
            });
            // Nothing here may stop the test before the thread is told to end.
            let args = json!({"path": "~/Documents", "pattern": "needle"});
            let found: Vec<_> = (0..3000)
                .map(|_| home.search(&asked(args.clone()), Path::new(""), &Stop::default()))
                .collect();
            over.set();
            let texts: Vec<_> = found.into_iter().map(|found| found.unwrap().text).collect();
            assert!(texts.iter().any(|text| text.contains("my needle")));
            assert!(!texts.iter().any(|text| text.contains("secret")));
        });
    }

    #[test]
    fn a_search_ends_at_each_of_its_limits_and_says_so() {
        let mut home = Home::new();
        for name in 0..8 {
            home.put(&format!("{name}.md"), "a needle\n");
        }
        let args = json!({"path": "~/Documents", "pattern": "needle"});
        assert_eq!(search(&home, args.clone()).note, "");
        let limits = home.files.limits.clone();

        home.files.limits.search_files = 5;
        let note = search(&home, args.clone()).note;
        assert!(note.contains("after looking at 5 files"), "{note}");

        home.files.limits = limits.clone();
        home.files.limits.search_bytes = 20;
        let note = search(&home, args.clone()).note;
        assert!(note.contains("after reading 20 bytes of text"), "{note}");

        home.files.limits = limits.clone();
        home.files.limits.search_file_bytes = 4;
        let note = search(&home, args.clone()).note;
        assert!(note.contains("8 files too big to search"), "{note}");

        home.files.limits = limits;
        home.files.limits.search_s = 0.0;
        let found = search(&home, args);
        assert!(found.note.contains("at its time limit of 0 seconds"));
        assert!(found.truncated);
    }

    #[test]
    fn an_ordinary_pattern_goes_through_a_long_line() {
        let home = Home::new();
        let line = "No, the only good road goes over the old wood\u{2014}so go now. ".repeat(10);
        home.put("a.txt", &line);
        home.put("b.txt", "over to zzz\n");
        for pattern in [r".*o.*(?=zzz)", r".*o.*\bzzz"] {
            let args = json!({"path": "~/Documents", "pattern": pattern, "regex": true});
            let found = search(&home, args);
            assert!(
                found.text.contains("b.txt:1: over to zzz"),
                "{}",
                found.text
            );
            assert_eq!(found.note, "");
        }
    }

    #[test]
    fn a_line_that_would_take_forever_is_passed_over_and_the_rest_is_searched() {
        let home = Home::new();
        home.put("a.txt", &("a".repeat(600) + "\n"));
        home.put("b.txt", "bcc\naac\n");
        for pattern in [r"(a*)a*a*\1c(?!b)", "(?<!b)a*a*a*(?!d)c"] {
            let args = json!({"path": "~/Documents", "pattern": pattern, "regex": true});
            let found = search(&home, args);
            assert!(found.text.contains("b.txt:2: aac"), "{}", found.text);
            assert_eq!(
                found.note,
                "1 line too slow to check passed over. Say the pattern more simply."
            );
            assert!(found.truncated);
        }
    }

    #[test]
    fn a_search_nobody_waits_for_ends() {
        let home = Home::new();
        home.put("a.md", "needle\n");
        let stop = Stop::default();
        stop.set();
        let args = asked(json!({"path": "~/Documents", "pattern": "needle"}));
        assert!(
            home.search(&args, Path::new(""), &stop)
                .unwrap()
                .text
                .starts_with("No matches")
        );
    }
}
