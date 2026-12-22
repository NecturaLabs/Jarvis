//! `list_files` and `search_files`: walks the folder without following a link and pages what it finds.
//! `contracts/cases/files.json` holds the tools of the Python host to the same answers.

use crate::{
    Error, Local, Result,
    files::{SKIP, mismatch, page_note, size},
    inert,
    storage::{self, Dir, Info, split},
    trust,
};
use regex::{Regex, RegexBuilder};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeSet,
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, Ordering},
};

/// The largest file a search reads.
const LARGEST: usize = 2 * 1024 * 1024;
const LARGEST_REGEX: usize = 1024 * 1024;
/// How much of a line a regular expression looks at.
const WIDEST: usize = 16 * 1024;
/// A file with a NUL in its first bytes is no text.
const PROBE: usize = 8192;
const EXCERPT: usize = 160;
/// How far into a line a match may begin before its excerpt starts later than the line.
const NEAR: usize = EXCERPT * 3 / 4;

struct Rows {
    op: &'static str,
    hash: Sha256,
    offset: usize,
    index: usize,
    more: bool,
    used: usize,
    text: Vec<String>,
    entries: Vec<Value>,
    prose: Vec<String>,
    /// Rows of this page that are what was asked for, and no line around it.
    found: usize,
    budget: usize,
}

impl Rows {
    /// Adds what one row says of a file. `excerpt` is the part of it that the file itself holds.
    fn add(&mut self, path: &str, info: &Info, line: String, excerpt: Option<String>, hit: bool) {
        for field in [self.op, path, &info.revision, &line] {
            self.hash.update(field.as_bytes());
            self.hash.update([0]);
        }
        self.index += 1;
        if self.index <= self.offset || self.more {
            return;
        }
        let cost = inert(&line).chars().count() + 1;
        if self.entries.len() >= if excerpt.is_some() { 100 } else { 200 }
            || self.used + cost > self.budget.saturating_sub(190)
        {
            self.more = true;
            return;
        }
        self.used += cost;
        self.found += usize::from(hit);
        self.text.push(line);
        self.entries.push(
            json!({"namespace":"local","source":self.op,"path":path,"revision":info.revision}),
        );
        if let Some(s) = excerpt {
            self.prose.push(s);
        }
    }
    fn finish(self, args: &Value, left_out: &str) -> Result<Value> {
        let rev = format!("{:x}", self.hash.finalize());
        if args.get("revision").is_some_and(|v| v != &rev) {
            return Err(mismatch(self.op));
        }
        if self.more && self.entries.is_empty() {
            return Err(Error::invalid("Entry exceeds the available result budget."));
        }
        let end = self.offset + self.entries.len();
        let body = if self.text.is_empty() {
            "No entries.".into()
        } else {
            self.text.join("\n")
        };
        let note = page_note(&rev, end, self.more, self.op) + left_out;
        Ok(
            json!({"ok":true,"text":body,"entries":self.entries,"prose":self.prose.join("\n"),
            "note":note,"revision":rev,"next_offset":end,"found":self.found,
            "origin":"file","truncated":self.more}),
        )
    }
}

/// What one call looks for, and what it had to leave out.
struct Search {
    scope: PathBuf,
    /// None: only the names count.
    matcher: Option<Regex>,
    regex: bool,
    /// A pattern for names, and whether it is one for the path below the folder searched.
    glob: Option<(Regex, bool)>,
    mode: Mode,
    context: usize,
    large: usize,
    unread: usize,
    skipped: BTreeSet<&'static str>,
}

#[derive(Clone, Copy, PartialEq)]
enum Mode {
    Content,
    Files,
    Count,
}

impl Search {
    fn new(scope: &Path, args: &Value) -> Result<Self> {
        let (query, glob) = (args["query"].as_str(), args["glob"].as_str());
        if query.is_none() && glob.is_none() {
            return Err(Error::invalid("Give a query, a glob, or both."));
        }
        let matcher = query.map(|query| {
            let words = if args["regex"] == true {
                query.to_owned()
            } else {
                regex::escape(query)
            };
            RegexBuilder::new(&words)
                .case_insensitive(args["match_case"] != true)
                .size_limit(LARGEST_REGEX)
                .build()
                .map_err(|_| Error::invalid("That is no regular expression, or too large a one."))
        });
        let glob = glob.map(|glob| {
            if glob.starts_with('/') || glob.split('/').any(|part| part == "..") {
                return Err(Error::invalid(
                    "A glob is a name pattern such as *.py or src/*.py, with no .. and no leading /.",
                ));
            }
            Ok((names(glob)?, glob.contains('/')))
        });
        Ok(Self {
            scope: scope.to_path_buf(),
            mode: match args["mode"].as_str() {
                Some("count") if matcher.is_some() => Mode::Count,
                Some("files" | "count") => Mode::Files,
                _ if matcher.is_none() => Mode::Files,
                _ => Mode::Content,
            },
            matcher: matcher.transpose()?,
            regex: args["regex"] == true,
            glob: glob.transpose()?,
            context: args["context"].as_u64().unwrap_or(0) as usize,
            large: 0,
            unread: 0,
            skipped: BTreeSet::new(),
        })
    }

    fn wants(&self, path: &Path) -> bool {
        self.glob.as_ref().is_none_or(|(glob, below)| {
            let name = if *below {
                path.strip_prefix(&self.scope).ok()
            } else {
                path.file_name().map(Path::new)
            };
            name.and_then(Path::to_str)
                .is_some_and(|name| glob.is_match(&name.replace('\\', "/")))
        })
    }

    fn left_out(&self) -> String {
        let mut said = String::new();
        if self.large > 0 {
            let files = if self.large == 1 { "file" } else { "files" };
            said = format!(" Passed over {} {files} larger than 2 MB.", self.large);
        }
        if self.unread > 0 {
            let what = if self.unread == 1 {
                "file or folder"
            } else {
                "files or folders"
            };
            said.push_str(&format!(" Could not read {} {what}.", self.unread));
        }
        if !self.skipped.is_empty() {
            let names: Vec<_> = self.skipped.iter().copied().collect();
            said.push_str(&format!(" Folders left out: {}.", names.join(", ")));
        }
        said
    }
}

/// Reads a pattern for names as the shell does, in any case: `*`, `?`, `[a-c]` and `[!a-c]`.
fn names(pattern: &str) -> Result<Regex> {
    let chars: Vec<char> = pattern.chars().collect();
    let mut words = String::from(r"\A");
    let mut at = 0;
    while at < chars.len() {
        let ch = chars[at];
        at += 1;
        match ch {
            '*' => words.push_str(".*"),
            '?' => words.push('.'),
            '[' => {
                let not = usize::from(chars.get(at) == Some(&'!'));
                // A bracket right at the start is one of the characters.
                let end = chars
                    .iter()
                    .skip(at + not + 1)
                    .position(|&c| c == ']')
                    .map(|n| at + not + 1 + n);
                if let Some(end) = end {
                    words.push_str(&class(&chars[at + not..end], not == 1));
                    at = end + 1;
                } else {
                    words.push_str(r"\[");
                }
            }
            _ => words.push_str(&regex::escape(ch.encode_utf8(&mut [0; 4]))),
        }
    }
    words.push_str(r"\z");
    RegexBuilder::new(&words)
        .case_insensitive(true)
        .dot_matches_new_line(true)
        .build()
        .map_err(|_| Error::invalid("That glob is too long."))
}

fn class(chars: &[char], not: bool) -> String {
    let code = |c: char| format!(r"\x{{{:x}}}", c as u32);
    let mut words = String::new();
    let mut at = 0;
    while at < chars.len() {
        let (low, mut high) = (chars[at], chars[at]);
        if chars.get(at + 1) == Some(&'-')
            && let Some(&end) = chars.get(at + 2)
        {
            high = end;
            at += 2;
        }
        at += 1;
        if low <= high {
            words.push_str(&format!("{}-{}", code(low), code(high)));
        }
    }
    match (words.is_empty(), not) {
        (true, true) => ".".into(),
        (true, false) => r"[^\s\S]".into(),
        (_, true) => format!("[^{words}]"),
        (_, false) => format!("[{words}]"),
    }
}

/// The part of a line to show: its start, or the match when that is further along.
fn excerpt(line: &str, start: usize) -> String {
    let shown = line.trim();
    let cut = line.len() - line.trim_start().len();
    let before = shown.get(..start.saturating_sub(cut));
    let near = before.map_or(0, |s| s.chars().count());
    if near < NEAR || shown.chars().count() <= EXCERPT {
        return shown.chars().take(EXCERPT).collect();
    }
    let part = shown.chars().skip(near - EXCERPT / 3).take(EXCERPT);
    std::iter::once('…').chain(part).collect()
}

impl Local {
    pub(crate) fn discover(
        &self,
        op: &str,
        scope: &Path,
        args: &Value,
        cancel: &AtomicBool,
    ) -> Result<Value> {
        let mut search = (op == "search_files")
            .then(|| Search::new(scope, args))
            .transpose()?;
        let mut rows = Rows {
            op: if search.is_some() {
                "search_files"
            } else {
                "list_files"
            },
            hash: Sha256::new(),
            offset: args["offset"].as_u64().unwrap_or(0) as usize,
            index: 0,
            more: false,
            used: 0,
            text: Vec::new(),
            entries: Vec::new(),
            prose: Vec::new(),
            found: 0,
            budget: self.budget,
        };
        let mut asked = args.clone();
        if let Some(asked) = asked.as_object_mut() {
            // What a call leaves out is the same as what it says by default.
            asked.retain(|key, value| {
                !["offset", "revision", "path"].contains(&key.as_str())
                    && ![json!(false), json!(0), json!("content")].contains(value)
            });
        }
        rows.hash
            .update(json!([rows.op, self.label(scope), asked]).to_string());
        if let Some(search) = &mut search
            && let Ok((parent, leaf)) = split(scope)
            && let info = Dir::open(parent, false)?.metadata(leaf)?
            && !info.dir
        {
            if !trust::valid_name(leaf) || leaf.chars().any(char::is_control) {
                return Err(Error::invalid("That name cannot be shown."));
            }
            search.scope = parent.to_path_buf();
            self.search(scope, &info, search, &mut rows, cancel)?;
            return rows.finish(args, &search.left_out());
        }
        let named = args["pattern"].as_str().map(names).transpose()?;
        let mut pending = vec![scope.to_path_buf()];
        while let Some(path) = pending.pop() {
            self.check(cancel)?;
            if let Some(search) = &mut search
                && path != scope
                && Dir::open(&path, false).is_err()
            {
                search.unread += 1;
                continue;
            }
            let (mut dirs, mut files) = self.entries(&path, pending.len(), cancel)?;
            if let Some(search) = &mut search {
                dirs.sort_by(|a, b| a.0.cmp(&b.0));
                files.sort_by(|a, b| a.0.cmp(&b.0));
                for (name, _) in dirs.into_iter().rev() {
                    if let Some(skipped) = SKIP.iter().find(|&&skip| skip == name) {
                        search.skipped.insert(skipped);
                    } else {
                        pending.push(path.join(name));
                    }
                }
                for (name, info) in files {
                    self.search(&path.join(name), &info, search, &mut rows, cancel)?;
                }
                continue;
            }
            for group in [&mut dirs, &mut files] {
                group.sort_by_cached_key(|(name, _)| (name.to_lowercase(), name.clone()));
            }
            for (name, info) in dirs.into_iter().chain(files) {
                if named.as_ref().is_some_and(|named| !named.is_match(&name)) {
                    continue;
                }
                let label = self.label(&path.join(name));
                let line = if info.dir {
                    format!("dir  {label}")
                } else if info.link {
                    format!("link {label}")
                } else if args["changed"] == true {
                    let size = size(info.size);
                    format!("file {label} ({size}, {})", self.changed(&info))
                } else {
                    format!("file {label} ({})", size(info.size))
                };
                rows.add(&label, &info, line, None, true);
            }
        }
        let left_out = search.map(|search| search.left_out()).unwrap_or_default();
        rows.finish(args, &left_out)
    }

    /// What a folder holds that may be seen: its folders, and its files and links.
    #[allow(clippy::type_complexity)]
    fn entries(
        &self,
        path: &Path,
        pending: usize,
        cancel: &AtomicBool,
    ) -> Result<(Vec<(String, Info)>, Vec<(String, Info)>)> {
        let dir = Dir::open(path, false)?;
        let mut files = Vec::new();
        let mut dirs = Vec::new();
        let mut overflow = false;
        dir.visit(|name| {
            if cancel.load(Ordering::Relaxed) {
                return false;
            }
            if files.len() + dirs.len() + pending >= 100_000 {
                overflow = true;
                return false;
            }
            let Some(name) = name else { return true };
            if !trust::valid_name(name)
                || name.chars().any(char::is_control)
                || self.protected(&path.join(name))
            {
                return true;
            }
            if let Ok(info) = dir.metadata(name) {
                if info.dir {
                    dirs.push((name.to_owned(), info));
                } else if info.regular || info.link {
                    files.push((name.to_owned(), info));
                }
            }
            true
        })?;
        if overflow {
            return Err(Error::invalid(
                "Folder too large. Choose a narrower search path.",
            ));
        }
        Ok((dirs, files))
    }

    fn changed(&self, info: &Info) -> String {
        jiff::Timestamp::from_second(info.modified as i64)
            .unwrap_or_default()
            .to_zoned_datetime(self.zone.clone())
            .strftime("%Y-%m-%d %H:%M")
            .to_string()
    }

    fn search(
        &self,
        path: &Path,
        info: &Info,
        search: &mut Search,
        rows: &mut Rows,
        cancel: &AtomicBool,
    ) -> Result<()> {
        self.check(cancel)?;
        if !info.regular || !search.wants(path) {
            return Ok(());
        }
        let label = self.label(path);
        let Some(matcher) = &search.matcher else {
            rows.add(&label, info, label.clone(), None, true);
            return Ok(());
        };
        if info.single && info.size > LARGEST as u64 {
            search.large += 1;
            return Ok(());
        }
        let Ok((raw, info)) = storage::read(path, LARGEST) else {
            search.unread += 1;
            return Ok(());
        };
        if raw[..raw.len().min(PROBE)].contains(&0) {
            return Ok(());
        }
        let content = String::from_utf8_lossy(&raw);
        let lines: Vec<&str> = content.lines().collect();
        let mut hits = Vec::new();
        let mut looked = 0;
        for (index, line) in lines.iter().enumerate() {
            if looked == 0 || looked > 64 * 1024 {
                if cancel.load(Ordering::Relaxed) {
                    return Err(Error::cancelled());
                }
                looked = 1;
            }
            looked += line.len();
            let line = if search.regex {
                &line[..line.floor_char_boundary(WIDEST)]
            } else {
                line
            };
            if let Some(found) = matcher.find(line) {
                hits.push((index, found.start()));
                if search.mode == Mode::Files {
                    break;
                }
            }
        }
        if hits.is_empty() {
            return Ok(());
        }
        match search.mode {
            Mode::Files => rows.add(&label, &info, label.clone(), None, true),
            Mode::Count => {
                let line = format!("{label}: {}", hits.len());
                rows.add(&label, &info, line, None, true);
            }
            Mode::Content => {
                let mut next = 0;
                for (at, &(index, start)) in hits.iter().enumerate() {
                    let until = hits.get(at + 1).map_or(lines.len(), |hit| hit.0);
                    let first = index.saturating_sub(search.context).max(next);
                    let last = (index + search.context + 1).min(until);
                    // A gap to the rows above: another part of this file, or another file.
                    let apart = search.context > 0 && rows.index > 0 && (next == 0 || first > next);
                    for (line, text) in lines.iter().enumerate().take(last).skip(first) {
                        let hit = line == index;
                        let mark = if hit { ':' } else { '-' };
                        let shown = excerpt(text, if hit { start } else { 0 });
                        let gap = if apart && line == first { "--\n" } else { "" };
                        let row = format!("{gap}{label}{mark}{}{mark} {shown}", line + 1);
                        rows.add(&label, &info, row, Some(shown), hit);
                    }
                    next = last;
                }
            }
        }
        Ok(())
    }
}
