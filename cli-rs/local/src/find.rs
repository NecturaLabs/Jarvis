//! `list_files` and `search_files`: walks folders, nearest first, without following a link and pages what it finds.
//! `contracts/cases/files.json` holds the tools of the Python host to the same answers.

use crate::{
    Error, Local, Result,
    encoding::readable,
    files::{SKIP, mismatch, page_note, size},
    places::{Places, unlikely},
    quoted,
    storage::{Dir, Info, Kind, split},
    trust,
};
use regex::{Regex, RegexBuilder};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeSet, VecDeque},
    path::{Path, PathBuf},
    sync::{
        Mutex,
        atomic::{AtomicBool, AtomicUsize, Ordering},
    },
    time::{Duration, Instant},
};

/// The largest file a search reads.
const LARGEST: usize = 2 * 1024 * 1024;
const LARGEST_REGEX: usize = 1024 * 1024;
/// How much of a line a regular expression looks at.
const WIDEST: usize = 16 * 1024;
const EXCERPT: usize = 160;
/// How far into a line a match may begin before its excerpt starts later than the line.
const NEAR: usize = EXCERPT * 3 / 4;

/// How long a search for a name goes on to deeper folders once it found something, and how long to
/// more folders as deep as those.
const ENOUGH: Duration = Duration::from_secs(1);
const PLENTY: Duration = Duration::from_secs(2);
/// How often a search looks whether it may still read here.
const LOOK_UP: Duration = Duration::from_millis(100);
/// How many folders are read ahead, and by how many threads.
const AHEAD: usize = 256;
const READERS: usize = 8;
/// A file with more matching lines than this is read once more when its turn comes.
const KEPT_HITS: usize = 200;
/// Searches that were cut and can go on.
const CUT_SEARCHES: usize = 4;
/// How many files below a folder are listed along with it, and what it never lists of them: what a
/// build made.
const BELOW: usize = 60;
const BUILT: [&str; 2] = ["target", "dist"];
/// What the note of a page may take of its budget.
const ROOM: usize = 190;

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
    /// Rows that the page before told already of the file it ended in.
    skip: usize,
    budget: usize,
}

impl Rows {
    fn new(op: &'static str, scope: &str, args: &Value, budget: usize) -> Self {
        let mut asked = args.clone();
        if let Some(asked) = asked.as_object_mut() {
            // What a call leaves out is the same as what it says by default.
            asked.retain(|key, value| {
                !["offset", "revision", "path"].contains(&key.as_str())
                    && ![json!(false), json!(0), json!("content")].contains(value)
            });
        }
        Self {
            op,
            hash: Sha256::new_with_prefix(json!([op, scope, asked]).to_string()),
            offset: args["offset"].as_u64().unwrap_or(0) as usize,
            index: 0,
            more: false,
            used: 0,
            text: Vec::new(),
            entries: Vec::new(),
            prose: Vec::new(),
            found: 0,
            skip: 0,
            budget,
        }
    }
    fn count(&mut self, path: &str, info: &Info, line: &str) {
        for field in [self.op, path, &info.revision, line] {
            self.hash.update(field.as_bytes());
            self.hash.update([0]);
        }
        self.index += 1;
    }
    /// Adds what one row says of a file. `excerpt` is the part of it that the file itself holds.
    fn add(&mut self, path: &str, info: &Info, line: String, excerpt: Option<String>, hit: bool) {
        if self.more {
            return;
        }
        if self.skip > 0 {
            self.skip -= 1;
            return;
        }
        if self.index < self.offset {
            self.count(path, info, &line);
            return;
        }
        let cost = quoted(&line).chars().count() + 1;
        if self.entries.len() >= if excerpt.is_some() { 100 } else { 200 }
            || self.used + cost > self.budget.saturating_sub(ROOM)
        {
            self.more = true;
            return;
        }
        self.count(path, info, &line);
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
    fn revision(&self) -> String {
        jarvis_contracts::words::hex(&self.hash.clone().finalize())
    }
    /// `cut` says that the search itself stopped before it had looked everywhere.
    fn finish(self, cut: bool, left_out: &str) -> Result<Value> {
        if self.more && self.entries.is_empty() {
            return Err(Error::invalid("Entry exceeds the available result budget."));
        }
        let more = self.more || cut;
        let revision = self.revision();
        let end = self.offset + self.entries.len();
        let body = if self.text.is_empty() {
            "No entries.".into()
        } else {
            self.text.join("\n")
        };
        let note = page_note(&revision, end, more, self.op) + left_out;
        Ok(
            json!({"ok":true,"text":body,"entries":self.entries,"prose":self.prose.join("\n"),
            "note":note,"revision":revision,"next_offset":end,"found":self.found,
            "origin":"file","truncated":more}),
        )
    }
}

/// What a search still has to look through, nearest first.
#[derive(Clone, Default)]
struct Walk {
    near: VecDeque<(PathBuf, usize)>,
    /// Where the user's own things seldom are. It comes last.
    late: VecDeque<(PathBuf, usize)>,
    /// Those next in line, read already.
    ahead: VecDeque<Listed>,
    /// The folder at work, how deep it is, and what in it is wanted. A folder's name ends with `/`.
    folder: PathBuf,
    depth: usize,
    wanted: VecDeque<Wanted>,
    /// How many rows of the first one were told on the page before.
    told: usize,
    /// Where to go on when the open folder has nothing.
    elsewhere: Vec<PathBuf>,
    starts: Vec<PathBuf>,
    /// It holds more than the user's own work, so it matters what comes first.
    wide: bool,
    looked: usize,
    found: bool,
}

impl Walk {
    fn from(starts: Vec<PathBuf>, wide: bool) -> Self {
        Self {
            near: starts.iter().map(|start| (start.clone(), 0)).collect(),
            starts,
            wide,
            ..Self::default()
        }
    }
    /// Whether the folder next in line is further from the start than the one at work.
    fn deeper(&self) -> bool {
        let mut next = self.ahead.iter().map(|folder| folder.depth);
        let near = || self.near.front().or(self.late.front()).map(|next| next.1);
        next.next().or_else(near) != Some(self.depth)
    }

    /// The next folder, unless what was found is enough: matches near the start are likelier meant
    /// than those far below.
    fn next(&mut self, enough: bool, read: impl Fn(Vec<(PathBuf, usize)>) -> Vec<Listed>) -> Next {
        if self.ahead.is_empty() {
            if self.near.is_empty() && self.late.is_empty() && !self.found {
                let starts = std::mem::take(&mut self.elsewhere);
                self.wide |= !starts.is_empty();
                self.near
                    .extend(starts.iter().map(|path| (path.clone(), 0)));
                self.starts.extend(starts);
            }
            let late = self.near.is_empty();
            let queue = if late { &mut self.late } else { &mut self.near };
            let batch: Vec<_> = queue.drain(..queue.len().min(AHEAD)).collect();
            self.ahead = read(batch).into();
            for folder in &mut self.ahead {
                folder.late = late;
            }
        }
        match self.ahead.front() {
            None => Next::Nothing,
            Some(_) if enough && self.found => Next::Deeper,
            Some(_) => self.ahead.pop_front().map_or(Next::Nothing, Next::Folder),
        }
    }
}

/// What a folder holds: what is wanted of it, and the folders in it.
#[derive(Clone)]
struct Listed {
    path: PathBuf,
    depth: usize,
    late: bool,
    readable: bool,
    folders: Vec<String>,
    files: Vec<Wanted>,
}

/// A name that is wanted, with what was found in the file where that was looked at ahead.
#[derive(Clone)]
struct Wanted {
    name: String,
    seen: Option<Seen>,
}

impl From<String> for Wanted {
    fn from(name: String) -> Self {
        Self { name, seen: None }
    }
}

/// What a look into a file gave.
#[derive(Clone)]
enum Seen {
    Nothing,
    Unread,
    Large,
    /// How many lines match, and the rows to tell of them.
    Hits(Info, usize, Vec<Told>),
}

/// One line of a file, and whether it matches or stands beside one that does.
#[derive(Clone)]
struct Told {
    line: usize,
    text: String,
    hit: bool,
    /// Lines are left out before it.
    apart: bool,
}

enum Next {
    Nothing,
    Folder(Listed),
    /// Only folders further from the start are left.
    Deeper,
}

/// Why a search ended before it had looked everywhere.
#[derive(Clone, Copy, PartialEq)]
enum Why {
    /// The page is full.
    Page,
    Time,
    /// What lies near was found.
    Near,
}

/// A search that was cut, and can go on.
pub(crate) struct Cut {
    revision: String,
    asked: String,
    search: Search,
    walk: Walk,
    hash: Sha256,
    index: usize,
}

/// What one call looks for, and what it had to leave out.
#[derive(Clone)]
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
    /// Network and removable drives on the way.
    closed: BTreeSet<String>,
    /// Names that hold the words, while no text did.
    named: Vec<PathBuf>,
    /// The words of a search for text as a part of a name.
    like: Option<Regex>,
}

/// How many names are told that hold the words of a search for text.
const NAMED: usize = 8;

/// The words of a search that are a pattern for names and hardly text: `*report*`, `*.pdf`.
fn meant_as_name(args: &Value) -> Option<&str> {
    let query = args["query"].as_str()?;
    let inner = query.strip_prefix('*')?.trim_end_matches('*');
    let plain = |c: char| c.is_alphanumeric() || matches!(c, '-' | '_' | '.');
    let one = !inner.is_empty() && inner.chars().all(plain);
    let ends = query.ends_with('*') || inner.starts_with('.');
    let alone = args["glob"].is_null() && args["regex"] != true;
    (one && ends && alone && !query.starts_with("**")).then_some(query)
}

#[derive(Clone, Copy, PartialEq)]
enum Mode {
    Content,
    Files,
    Count,
}

impl Search {
    fn new(scope: &Path, args: &Value) -> Result<Self> {
        let (query, glob) = match meant_as_name(args) {
            Some(name) => (None, Some(name)),
            None => (args["query"].as_str(), args["glob"].as_str()),
        };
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
            Ok((names(glob, true)?, glob.contains('/')))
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
            closed: BTreeSet::new(),
            named: vec![],
            like: match (query, args["regex"] == true || args["glob"].is_string()) {
                (Some(query), false) => names(&format!("*{}*", query.trim()), true).ok(),
                _ => None,
            },
        })
    }

    /// Whether a folder of that name is a match itself. `*` asks for every file.
    fn wants_folders(&self) -> bool {
        let every = |glob: &Regex| glob.is_match("") && glob.is_match("a");
        self.matcher.is_none() && self.glob.as_ref().is_some_and(|(glob, _)| !every(glob))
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

    /// Keeps a name that holds the words that no text has held yet.
    fn note_name(&mut self, folder: &Path, name: &str) {
        if self.named.len() < NAMED && self.like.as_ref().is_some_and(|like| like.is_match(name)) {
            self.named.push(folder.join(name));
        }
    }

    /// Reads folders with several threads, in the order given. A file that there is no time for is
    /// left to be looked at when its turn comes.
    fn read_ahead(
        &self,
        batch: Vec<(PathBuf, usize)>,
        until: Instant,
        cancel: &AtomicBool,
    ) -> Vec<Listed> {
        let over = || cancel.load(Ordering::Relaxed) || Instant::now() >= until;
        let next = AtomicUsize::new(0);
        let done = Mutex::new(Vec::with_capacity(batch.len()));
        let work = || {
            while let Some((path, depth)) = batch.get(next.fetch_add(1, Ordering::Relaxed)) {
                let listed = self.list(path, *depth, &over);
                let mut done = done.lock().unwrap_or_else(|e| e.into_inner());
                done.push(listed);
            }
        };
        if batch.len() < 2 {
            work();
        } else {
            std::thread::scope(|scope| {
                for _ in 0..batch.len().min(READERS) {
                    scope.spawn(work);
                }
            });
        }
        let done = done.into_inner().unwrap_or_else(|e| e.into_inner());
        let mut places: std::collections::HashMap<_, _> = (done.into_iter())
            .map(|listed| (listed.path.clone(), listed))
            .collect();
        (batch.iter().filter_map(|(path, _)| places.remove(path))).collect()
    }

    fn list(&self, path: &Path, depth: usize, over: &dyn Fn() -> bool) -> Listed {
        let (mut folders, mut files) = (Vec::new(), Vec::new());
        let dir = Dir::open(path, false);
        let visited = dir.as_ref().map(|dir| {
            dir.visit_kinds(|name, kind| {
                let Some(name) = name.filter(|name| shown(name)) else {
                    return true;
                };
                let info = (kind == Kind::Unknown)
                    .then(|| dir.metadata(name).ok())
                    .flatten();
                let info = info.as_ref();
                if kind == Kind::Folder || info.is_some_and(|info| info.dir) {
                    folders.push(name.to_owned());
                } else if (kind == Kind::File || info.is_some_and(|info| info.regular))
                    && self.wants(&path.join(name))
                {
                    files.push(name.to_owned());
                }
                true
            })
        });
        folders.sort();
        files.sort();
        let ahead = |name: String| {
            let look = self.matcher.is_some() && !over();
            let seen = match &dir {
                Ok(dir) if look => match self.examine(dir, &name) {
                    Seen::Hits(_, _, rows) if rows.len() > KEPT_HITS => None,
                    seen => Some(seen),
                },
                _ => None,
            };
            Wanted { name, seen }
        };
        Listed {
            path: path.to_path_buf(),
            depth,
            late: false,
            readable: matches!(visited, Ok(Ok(()))),
            folders,
            files: files.into_iter().map(ahead).collect(),
        }
    }

    /// Looks at one name: whether it is there, and what in the file matches.
    fn examine(&self, dir: &Dir, name: &str) -> Seen {
        let Ok(info) = dir.metadata(name.trim_end_matches('/')) else {
            return Seen::Unread;
        };
        if !info.regular && !name.ends_with('/') {
            return Seen::Nothing;
        }
        let Some(matcher) = &self.matcher else {
            return Seen::Hits(info, 0, Vec::new());
        };
        if info.single && info.size > LARGEST as u64 {
            return Seen::Large;
        }
        let Ok((raw, info)) = dir.read(name, LARGEST) else {
            return Seen::Unread;
        };
        let Some(content) = readable(&raw) else {
            return Seen::Nothing;
        };
        // Most files hold none of the words, and one look at the whole text shows that.
        if !self.regex && !matcher.is_match(&content) {
            return Seen::Nothing;
        }
        let lines: Vec<&str> = content.lines().collect();
        let mut hits = Vec::new();
        for (index, line) in lines.iter().enumerate() {
            let line = if self.regex {
                &line[..line.floor_char_boundary(WIDEST)]
            } else {
                line
            };
            if let Some(found) = matcher.find(line) {
                hits.push((index, found.start()));
                if self.mode == Mode::Files {
                    break;
                }
            }
        }
        if hits.is_empty() {
            return Seen::Nothing;
        }
        let mut rows = Vec::new();
        let mut next = 0;
        for (at, &(index, start)) in hits.iter().enumerate() {
            if self.mode != Mode::Content {
                break;
            }
            let until = hits.get(at + 1).map_or(lines.len(), |hit| hit.0);
            let first = index.saturating_sub(self.context).max(next);
            let last = (index + self.context + 1).min(until);
            for (line, text) in lines.iter().enumerate().take(last).skip(first) {
                let hit = line == index;
                rows.push(Told {
                    line: line + 1,
                    text: excerpt(text, if hit { start } else { 0 }),
                    hit,
                    // A gap to the rows above: another part of this file, or another file.
                    apart: self.context > 0 && line == first && (next == 0 || first > next),
                });
            }
            next = last;
        }
        Seen::Hits(info, hits.len(), rows)
    }

    fn tell(&mut self, label: &str, folder: bool, seen: Seen, rows: &mut Rows) {
        let (info, count, told) = match seen {
            Seen::Nothing => return,
            Seen::Unread => return self.unread += 1,
            Seen::Large => return self.large += 1,
            Seen::Hits(info, count, told) => (info, count, told),
        };
        match self.mode {
            Mode::Files => {
                let end = if folder && !label.ends_with('/') {
                    "/"
                } else {
                    ""
                };
                let label = format!("{label}{end}");
                rows.add(&label, &info, label.clone(), None, true);
            }
            Mode::Count => rows.add(label, &info, format!("{label}: {count}"), None, true),
            Mode::Content => {
                for Told {
                    line,
                    text,
                    hit,
                    apart,
                } in told
                {
                    let mark = if hit { ':' } else { '-' };
                    let gap = if apart && rows.index > 0 { "--\n" } else { "" };
                    let row = format!("{gap}{label}{mark}{line}{mark} {text}");
                    rows.add(label, &info, row, Some(text), hit);
                }
            }
        }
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

/// Reads a pattern for names as the shell does: `*`, `?`, `[a-c]`, `[!a-c]` and `{one,other}`.
pub(crate) fn names(pattern: &str, any_case: bool) -> Result<Regex> {
    let chars: Vec<char> = pattern.chars().collect();
    let mut words = String::from(r"\A");
    let mut at = 0;
    let mut open = 0;
    while at < chars.len() {
        let ch = chars[at];
        at += 1;
        match ch {
            '{' if chars[at..].contains(&'}') => {
                open += 1;
                words.push_str("(?:");
            }
            '}' if open > 0 => {
                open -= 1;
                words.push(')');
            }
            ',' if open > 0 => words.push('|'),
            // Nobody remembers how the words of a name were joined.
            ' ' if any_case => words.push_str("[ _.-]?"),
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
    // Two that open before one that closes leave one open.
    words.push_str(&")".repeat(open));
    words.push_str(r"\z");
    RegexBuilder::new(&words)
        .case_insensitive(any_case)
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

/// Whether a name can be told in a row of its own.
fn shown(name: &str) -> bool {
    trust::valid_name(name) && !name.chars().any(char::is_control)
}

impl Local {
    pub(crate) fn discover(
        &mut self,
        op: &str,
        scope: &Path,
        args: &Value,
        cancel: &AtomicBool,
    ) -> Result<Value> {
        if op == "search_files" {
            return self.find(scope, args, cancel);
        }
        let given = args["revision"].as_str();
        let mut rows = Rows::new("list_files", &self.label(scope), args, self.budget);
        let mut before = (rows.offset == 0).then(|| rows.revision());
        let named = args["pattern"]
            .as_str()
            .map(|name| names(name, true))
            .transpose()?;
        let (mut dirs, mut files) = self.entries(scope, cancel)?;
        for group in [&mut dirs, &mut files] {
            group.sort_by_cached_key(|(name, _)| (name.to_lowercase(), name.clone()));
        }
        let everything = named.is_none() && rows.offset == 0;
        let dated = args["changed"] == true;
        let folders: Vec<_> = dirs.iter().map(|(name, _)| scope.join(name)).collect();
        for (name, info) in dirs.into_iter().chain(files) {
            if named.as_ref().is_some_and(|named| !named.is_match(&name)) {
                continue;
            }
            let label = self.label(&scope.join(name));
            let line = if info.dir {
                format!("dir  {label}")
            } else if info.link {
                format!("link {label}")
            } else {
                format!("file {label} ({})", self.told(&info, dated))
            };
            rows.add(&label, &info, line, None, true);
            if rows.index == rows.offset {
                before = Some(rows.revision());
            }
            if rows.more {
                break;
            }
        }
        // The rows before this page are those that the page before ended with.
        let whole = rows.offset == 0 && given == Some(&rows.revision());
        if given.is_some() && given != before.as_deref() && !whole {
            return Err(mismatch("list_files"));
        }
        let mut listed = rows.finish(false, "")?;
        if everything && listed["truncated"] == false {
            listed["below"] = json!(self.below(folders, dated, cancel));
        }
        Ok(listed)
    }

    /// How large a file is, and when it changed if that was asked for.
    fn told(&self, info: &Info, dated: bool) -> String {
        let size = size(info.size);
        if dated {
            format!("{size}, {}", self.changed(info))
        } else {
            size
        }
    }

    /// The files in these folders and all folders in them, a row each. None when there are none, or
    /// more than one look at a small project should show.
    fn below(&self, mut folders: Vec<PathBuf>, dated: bool, cancel: &AtomicBool) -> Option<String> {
        let left_out = |path: &Path| {
            let name = path.file_name().and_then(|name| name.to_str());
            name.is_none_or(|name| {
                name.starts_with('.')
                    || SKIP.contains(&name)
                    || BUILT.contains(&name)
                    || self.hides(path, name)
            })
        };
        let (mut rows, mut looked) = (vec![], 0);
        folders.reverse();
        while let Some(folder) = folders.pop() {
            if left_out(&folder) {
                continue;
            }
            looked += 1;
            let (mut dirs, mut files) = self.entries(&folder, cancel).ok()?;
            if looked + dirs.len() > BELOW || rows.len() + files.len() > BELOW {
                return None;
            }
            files.sort_by(|a, b| a.0.cmp(&b.0));
            dirs.sort_by(|a, b| b.0.cmp(&a.0));
            rows.extend(files.into_iter().map(|(name, info)| {
                let label = self.label(&folder.join(name));
                format!("{label} ({})", self.told(&info, dated))
            }));
            folders.extend(dirs.into_iter().map(|(name, _)| folder.join(name)));
        }
        (!rows.is_empty()).then(|| rows.join("\n"))
    }

    /// Where a search begins, and where it goes on when it finds nothing there.
    fn walk(&self, scope: &Path, args: &Value, by_name: bool, places: &Places) -> Walk {
        let wide = !self.hosted && places.wide(scope);
        let mut starts = vec![scope.to_path_buf()];
        let mut elsewhere: Vec<_> = if self.looks_everywhere(scope, args, by_name) {
            (places.all())
                .filter(|place| *place != scope && place.is_dir() && !self.protected(place))
                .cloned()
                .collect()
        } else {
            vec![]
        };
        if wide {
            starts.append(&mut elsewhere);
        }
        Walk {
            elsewhere,
            ..Walk::from(starts, wide)
        }
    }

    /// Where things can be on this PC, for the instructions.
    pub fn this_pc(&self) -> String {
        let places = self.places.clone().unwrap_or_else(Places::of_this_pc);
        let said = |path: &PathBuf| path.display().to_string();
        let drives: Vec<_> = places.drives.iter().map(said).collect();
        let home = (places.home.iter()).map(|home| format!("The home folder is {}. ", said(home)));
        let mut out: String = home.collect();
        out.push_str(if cfg!(windows) {
            "Commands run in cmd.exe. One that uses PowerShell, such as Get-Content, runs in PowerShell; do not mix the two in one command. Tools of Unix such as tail, grep or sed are missing unless they were installed. "
        } else {
            "Commands run in /bin/sh. "
        });
        if !drives.is_empty() {
            out.push_str(&format!("The drives are {}. ", drives.join(", ")));
        }
        out.push_str("To find something whose place you do not know, search for its name first: search_files with glob alone and no path. Search for text only in a folder where it is likely. What is not in one place may be on another drive. ");
        out
    }

    /// Nobody said where a name is, and nobody has to be asked before this PC is searched for it.
    fn looks_everywhere(&self, scope: &Path, args: &Value, by_name: bool) -> bool {
        by_name
            && scope == self.root
            && matches!(args["path"].as_str().map(str::trim), None | Some("" | "."))
            && self.mode.automatic()
            && !self.editor
            && !self.hosted
    }

    fn find(&mut self, scope: &Path, args: &Value, cancel: &AtomicBool) -> Result<Value> {
        let begun = Instant::now();
        // The longer notes need their room, where there is any to give.
        let budget = self.budget - if self.budget > 4000 { 600 } else { 0 };
        let mut rows = Rows::new("search_files", &self.label(scope), args, budget);
        let asked = rows.revision();
        let given = args["revision"].as_str();
        let places = self.places.clone().unwrap_or_else(Places::of_this_pc);
        let cut = self
            .cuts
            .iter()
            .find(|cut| given == Some(cut.revision.as_str()));
        let (mut search, mut walk) = if let Some(cut) = cut {
            if cut.asked != asked || cut.index != rows.offset {
                return Err(mismatch("search_files"));
            }
            rows.hash = cut.hash.clone();
            rows.index = cut.index;
            rows.skip = cut.walk.told;
            (cut.search.clone(), cut.walk.clone())
        } else if given.is_some() && rows.offset > 0 {
            return Err(mismatch("search_files"));
        } else {
            let mut search = Search::new(scope, args)?;
            let walk = if let Ok((parent, leaf)) = split(scope)
                && !Dir::open(parent, false)?.metadata(leaf)?.dir
            {
                if !shown(leaf) {
                    return Err(Error::invalid("That name cannot be shown."));
                }
                search.scope = parent.to_path_buf();
                let wanted = search.wants(scope).then(|| leaf.to_owned().into());
                Walk {
                    folder: parent.to_path_buf(),
                    wanted: wanted.into_iter().collect(),
                    ..Walk::default()
                }
            } else {
                self.walk(scope, args, search.matcher.is_none(), &places)
            };
            (search, walk)
        };
        let until = begun + self.patience;
        let mut open = None;
        let mut checked = Instant::now();
        let mut stepped = false;
        let why = loop {
            if cancel.load(Ordering::Relaxed) {
                return Err(Error::cancelled());
            }
            if checked.elapsed() >= LOOK_UP {
                self.check(cancel)?;
                checked = Instant::now();
            }
            // Each call gets somewhere, so that going on ends, however slow the computer is.
            if stepped && Instant::now() >= until {
                break Some(Why::Time);
            }
            stepped = true;
            if let Some(wanted) = walk.wanted.front_mut() {
                let seen = match wanted.seen.take() {
                    Some(seen) => seen,
                    None => {
                        if open.is_none() {
                            open = Dir::open(&walk.folder, false).ok();
                        }
                        (open.as_ref())
                            .map_or(Seen::Unread, |dir| search.examine(dir, &wanted.name))
                    }
                };
                let label = self.label(&walk.folder.join(&wanted.name));
                let folder = wanted.name.ends_with('/');
                let (index, skipped) = (rows.index, rows.skip);
                search.tell(&label, folder, seen, &mut rows);
                walk.found |= rows.found > 0;
                if rows.more {
                    walk.told = skipped + rows.index - index;
                    break Some(Why::Page);
                }
                (walk.told, rows.skip) = (0, 0);
                walk.wanted.pop_front();
                continue;
            }
            open = None;
            let (by_name, spent) = (search.matcher.is_none() && walk.wide, begun.elapsed());
            let enough = by_name && spent >= if walk.deeper() { ENOUGH } else { PLENTY };
            let read = |batch| search.read_ahead(batch, until, cancel);
            match walk.next(enough, read) {
                Next::Nothing => break None,
                Next::Deeper => break Some(Why::Near),
                Next::Folder(folder) => {
                    // A folder that was asked for and cannot be read is an error, not a gap.
                    if walk.looked == 0 && !folder.readable {
                        Dir::open(&folder.path, false)?;
                    }
                    self.enter(folder, &places, &mut search, &mut walk);
                }
            }
        };
        if let Some(why) = why {
            if why != Why::Page {
                // A page that found nothing new still has a name of its own.
                rows.hash.update(format!("cut {}", walk.looked));
            }
            let cut = Cut {
                revision: rows.revision(),
                asked,
                hash: rows.hash.clone(),
                index: rows.index,
                search: search.clone(),
                walk: walk.clone(),
            };
            self.cuts.retain(|old| old.revision != cut.revision);
            self.cuts.push_front(cut);
            self.cuts.truncate(CUT_SEARCHES);
        } else if given.is_some_and(|given| given != rows.revision()) && rows.offset == 0 {
            return Err(mismatch("search_files"));
        }
        let mut said = search.left_out();
        said.push_str(&self.went(scope, args, &search, &walk, why, &places));
        rows.finish(why.is_some_and(|why| why != Why::Page), &said)
    }
    /// What a folder holds that may be seen: its folders, and its files and links.
    #[allow(clippy::type_complexity)]
    fn entries(
        &self,
        path: &Path,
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
            if files.len() + dirs.len() >= 100_000 {
                overflow = true;
                return false;
            }
            let Some(name) = name else { return true };
            if !shown(name) || self.protected(&path.join(name)) {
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

    /// Goes into a folder: what is wanted there is next, and the folders in it come later.
    fn enter(&self, folder: Listed, places: &Places, search: &mut Search, walk: &mut Walk) {
        walk.looked += 1;
        walk.depth = folder.depth;
        search.unread += usize::from(!folder.readable);
        let path = folder.path;
        for name in folder.folders {
            let below = path.join(&name);
            if let Some(skipped) = SKIP.iter().find(|&&skip| skip == name) {
                search.skipped.insert(skipped);
                continue;
            }
            if walk.starts.contains(&below) || self.hides(&below, &name) {
                continue;
            }
            search.note_name(&path, &name);
            if search.wants_folders() && search.wants(&below) {
                walk.wanted.push_back(format!("{name}/").into());
            }
            if places.closed(&below) {
                search.closed.insert(below.to_string_lossy().into_owned());
                continue;
            }
            let top = path.parent().is_none();
            let queue = if walk.wide && (folder.late || unlikely(&name, top)) {
                &mut walk.late
            } else {
                &mut walk.near
            };
            queue.push_back((below, walk.depth + 1));
        }
        let files = folder.files.into_iter();
        let open: Vec<_> = files
            .filter(|file| !self.hides(&path.join(&file.name), &file.name))
            .collect();
        for file in &open {
            search.note_name(&path, &file.name);
        }
        walk.wanted.extend(open);
        walk.folder = path;
    }

    /// `protected` for something in a folder that is not protected itself.
    fn hides(&self, path: &Path, name: &str) -> bool {
        trust::reserved(Path::new(name))
            || self.protected.iter().any(|dir| trust::under(path, dir))
            || self.shut.holds(&self.root, path)
    }

    /// Says where a search went, and what it did not look at.
    fn went(
        &self,
        scope: &Path,
        args: &Value,
        search: &Search,
        walk: &Walk,
        why: Option<Why>,
        places: &Places,
    ) -> String {
        let mut said = String::new();
        let by_name = search.matcher.is_none();
        let left = walk.near.len() + walk.late.len() + walk.ahead.len();
        let names = |paths: &mut dyn Iterator<Item = &Path>| {
            let names: Vec<_> = paths.map(|path| self.label(path)).collect();
            names.join(", ")
        };
        match why {
            Some(Why::Time) => {
                let seconds = self.patience.as_secs_f32();
                said.push_str(&format!(
                    " Stopped after {seconds:.0} s: looked through {} folders, nearest first. At least {left} more are left. Continue, or name a likelier folder with path.",
                    walk.looked
                ));
            }
            Some(Why::Near) => {
                said.push_str(" These are the matches nearest to the start. Continue to look in deeper folders.");
            }
            _ => {}
        }
        if walk.starts.len() > 1 {
            let starts = names(&mut walk.starts.iter().map(PathBuf::as_path));
            said.push_str(&format!(" Searched: {starts}."));
        } else if why.is_none() && !walk.found && by_name && scope == self.root {
            let mut others = places.all().filter(|place| *place != scope).peekable();
            if !self.hosted && !self.editor && others.peek().is_some() {
                let others = names(&mut others.map(PathBuf::as_path));
                said.push_str(&format!(
                    " Only the open folder was searched. Also on this PC: {others}. Name one with path."
                ));
            }
        }
        if by_name && why.is_none() && !walk.found && walk.looked > 0 {
            said.push_str(
                " Nothing there has such a name, also not in hidden folders. The same words will not be found in another way.",
            );
        }
        if let Some(name) = meant_as_name(args) {
            said.push_str(&format!(
                " {name} was read as a pattern for names. For text, leave the * out."
            ));
        } else if !search.named.is_empty() && !walk.found {
            let named = names(&mut search.named.iter().map(PathBuf::as_path));
            said.push_str(&format!(
                " No text holds the words, but these names do: {named}. For more names use glob without query."
            ));
        }
        // `/proc` and the like are nobody's drive.
        let apart = ["/proc", "/sys", "/dev", "/run"];
        let closed: Vec<_> = (search.closed.iter())
            .filter(|path| {
                !apart
                    .iter()
                    .any(|system| Path::new(path).starts_with(system))
            })
            .take(5)
            .map(String::as_str)
            .collect();
        if !closed.is_empty() {
            said.push_str(&format!(
                " Not entered, a network or removable drive: {}.",
                closed.join(", ")
            ));
        }
        let exact = args["glob"]
            .as_str()
            .filter(|glob| !glob.contains(['*', '?', '[', '{']));
        if let Some(name) = exact
            && by_name
            && !walk.found
        {
            said.push_str(&format!(
                " Only the whole name {name} counts. For a part of a name use *{name}*."
            ));
        }
        said
    }

    fn changed(&self, info: &Info) -> String {
        jiff::Timestamp::from_second(info.modified as i64)
            .unwrap_or_default()
            .to_zoned_datetime(self.zone.clone())
            .strftime("%Y-%m-%d %H:%M")
            .to_string()
    }
}
