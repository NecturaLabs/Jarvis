//! Inspect and edit the client's existing private long-term memory store.
use crate::{Profile, Reply, storage};
use anyhow::{Result, ensure};
use clap::Args;
use jiff::{Timestamp, civil::Date, tz::TimeZone};
use regex::Regex;
use rusqlite::{Connection, OpenFlags, OptionalExtension, TransactionBehavior, params};
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    io::{self, Write},
    path::Path,
    sync::LazyLock,
};
use unicode_normalization::UnicodeNormalization;

const SELECT: &str = "SELECT id,text,topics,saved,changed,outside,recalled,revision FROM memories";
const SEARCH_DEPTH: usize = 200;

#[derive(Args)]
pub struct Memory {
    #[arg(default_value="list",value_parser=["list","search","forget","correct"])]
    action: String,
    #[arg(allow_negative_numbers = true)]
    values: Vec<String>,
    #[arg(long,allow_negative_numbers=true,value_parser=days)]
    unused: Option<u64>,
    #[arg(long)]
    all: bool,
    #[arg(long)]
    yes: bool,
    #[arg(long)]
    topics: Option<String>,
}

fn days(input: &str) -> Result<u64, String> {
    input
        .parse::<u64>()
        .ok()
        .filter(|&n| n > 0 && input.bytes().all(|b| b.is_ascii_digit()))
        .ok_or_else(|| format!("'{input}' is not a number of days, one or more"))
}

struct Row {
    id: i64,
    text: String,
    topics: String,
    saved: f64,
    changed: f64,
    outside: bool,
    recalled: String,
    revision: i64,
}

fn time(seconds: f64) -> Timestamp {
    Timestamp::from_microsecond((seconds * 1e6).round() as i64).unwrap_or(Timestamp::UNIX_EPOCH)
}

fn stamp(seconds: f64) -> String {
    time(seconds).strftime("%Y-%m-%dT%H:%M:%S%:z").to_string()
}

fn day(seconds: f64) -> String {
    time(seconds)
        .to_zoned_datetime(TimeZone::system())
        .date()
        .to_string()
}

impl Row {
    fn read(row: &rusqlite::Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            id: row.get(0)?,
            text: row.get(1)?,
            topics: row.get(2)?,
            saved: row.get(3)?,
            changed: row.get(4)?,
            outside: row.get(5)?,
            recalled: row.get(6)?,
            revision: row.get(7)?,
        })
    }

    fn get(db: &Connection, id: i64) -> Result<Option<Self>> {
        Ok(db
            .query_row(&format!("{SELECT} WHERE id=?1"), [id], Self::read)
            .optional()?)
    }

    fn unchanged(&self, db: &Connection) -> Result<bool> {
        // Recall history may change during review. Retain the full precision of both timestamps.
        Ok(Self::get(db, self.id)?.is_some_and(|r| {
            self.revision == r.revision
                && self.saved == r.saved
                && self.changed == r.changed
                && self.text == r.text
                && self.topics == r.topics
                && self.outside == r.outside
        }))
    }

    fn used(&self) -> f64 {
        self.recalled
            .split_whitespace()
            .next_back()
            .and_then(|s| Date::strptime("%Y-%m-%d", s).ok())
            .and_then(|d| d.to_zoned_datetime(TimeZone::UTC).ok())
            .map_or(self.changed, |d| {
                self.changed.max(d.timestamp().as_second() as f64)
            })
    }

    fn data(&self) -> Value {
        json!({"id":self.id,"text":self.text,"topics":self.topics.lines().collect::<Vec<_>>(),
            "saved":stamp(self.saved),"changed":stamp(self.changed),"outside":self.outside,"used":stamp(self.used())})
    }

    fn display(&self) -> String {
        let mut text = format!("[{}] {}  {}", self.id, day(self.changed), self.text);
        let mut extras = Vec::new();
        if !self.topics.is_empty() {
            extras.push(format!("topics: {}", self.topics.replace('\n', ", ")));
        }
        if self.outside {
            extras.push("saved beside outside text".to_owned());
        }
        if !extras.is_empty() {
            text.push_str(&format!("  ({})", extras.join("; ")));
        }
        text
    }
}

fn open(path: &Path, write: bool) -> Result<Option<Connection>> {
    let folder = path.parent().unwrap();
    if !folder.try_exists()? {
        return Ok(None);
    }
    let dir = folder.symlink_metadata()?;
    ensure!(
        dir.is_dir(),
        "the memory folder is not a folder of the owner's own"
    );
    #[cfg(unix)]
    {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        ensure!(
            dir.uid() == rustix::process::geteuid().as_raw(),
            "the memory folder is not a folder of the owner's own"
        );
        if dir.mode() & 0o077 != 0 {
            std::fs::set_permissions(folder, std::fs::Permissions::from_mode(0o700))?;
        }
    }
    let meta = match path.symlink_metadata() {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        other => other?,
    };
    ensure!(
        !meta.is_symlink(),
        "the memory file is a link, which Jarvis does not follow"
    );
    ensure!(
        meta.is_file(),
        "the memory file is not a file of the owner's own"
    );
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        ensure!(
            meta.uid() == rustix::process::geteuid().as_raw(),
            "the memory file is not a file of the owner's own"
        );
        ensure!(
            meta.mode() & 0o077 == 0,
            "the memory file is not private (others can read it)"
        );
    }
    let flags = if write {
        OpenFlags::SQLITE_OPEN_READ_WRITE
    } else {
        OpenFlags::SQLITE_OPEN_READ_ONLY
    };
    let db = Connection::open_with_flags(path, flags | OpenFlags::SQLITE_OPEN_NOFOLLOW)?;
    db.busy_timeout(std::time::Duration::from_secs(2))?;
    db.execute_batch(
        "PRAGMA trusted_schema=OFF; PRAGMA secure_delete=ON; PRAGMA temp_store=MEMORY",
    )?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let opened = path.symlink_metadata()?;
        ensure!(
            (opened.dev(), opened.ino(), opened.mode(), opened.uid())
                == (meta.dev(), meta.ino(), meta.mode(), meta.uid()),
            "the memory file changed while it was opened"
        );
    }
    let mode: String = db.query_row("PRAGMA journal_mode", [], |r| r.get(0))?;
    ensure!(
        mode == "delete",
        "the memory file is in a journal mode Jarvis does not use ({mode})"
    );
    let version: i64 = db.query_row("PRAGMA user_version", [], |r| r.get(0))?;
    ensure!(
        version <= 1,
        "the memory file was written by a newer Jarvis"
    );
    Ok((version == 1).then_some(db))
}

// Grammar terms omitted by jarvis.longterm.words for the CLI's default language.
const GRAMMAR: &str =
    "a about after again all also am an and any are as at be because been before being but by can
could did do does doing don down for from had has have having he her here hers him his how i if
in into is it its just me more most my no nor not now of off on once only or other our ours out
over own s same she should so some such t than that the their theirs them then there these they
this those through to too under until up us very was we were what when where which while who
whom why with would you your yours";

fn forms(db: &Connection, word: &str) -> Result<Vec<String>> {
    let len = word.chars().count();
    let stem: String = word.chars().take(len.saturating_sub(2).max(4)).collect();
    let mut stmt=db.prepare_cached("SELECT term FROM memory_vocab WHERE term>=?1 AND term<?2 AND length(term) BETWEEN ?3 AND ?4")?;
    let terms = stmt.query_map(
        params![
            stem,
            format!("{stem}\u{10ffff}"),
            len as i64 - 2,
            len as i64 + 2
        ],
        |r| r.get::<_, String>(0),
    )?;
    let mut found = Vec::new();
    for term in terms {
        let term = term?;
        let other = term.chars().count();
        let ending = match len.min(other) {
            0..=3 => 0,
            4 => 1,
            _ => 2,
        };
        if len.abs_diff(other) <= ending && (word.starts_with(&term) || term.starts_with(word)) {
            found.push(format!("\"{term}\""));
        }
    }
    Ok(found)
}

fn search(db: &Connection, query: &str, count: i64) -> Result<Vec<Row>> {
    // Tokenize the query with the same Unicode folding as the persistent index.
    db.execute_batch("CREATE VIRTUAL TABLE temp.asked USING fts5(words, tokenize='unicode61 remove_diacritics 2');
        CREATE VIRTUAL TABLE temp.asked_vocab USING fts5vocab('temp','asked','row')")?;
    db.execute("INSERT INTO temp.asked(words) VALUES(?1)", [query])?;
    let mut asked = db.prepare("SELECT term FROM temp.asked_vocab WHERE length(term)>1")?;
    let mut matches = db.prepare("SELECT rowid FROM memory_words WHERE memory_words MATCH ?1")?;
    let mut scores = HashMap::<i64, f64>::new();
    for word in asked.query_map([], |r| r.get::<_, String>(0))? {
        let word = word?;
        if GRAMMAR.split_whitespace().any(|w| w == word) {
            continue;
        }
        let forms = forms(db, &word)?;
        if forms.is_empty() {
            continue;
        }
        let ids = matches
            .query_map([forms.join(" OR ")], |r| r.get::<_, i64>(0))?
            .collect::<Result<Vec<_>, _>>()?;
        let weight = ((count.max(20) as f64 + 1.) / (ids.len() as f64 + 0.5)).ln();
        for id in ids {
            *scores.entry(id).or_default() += weight;
        }
    }
    let mut ids: Vec<_> = scores.keys().copied().collect();
    ids.sort_unstable_by(|a, b| scores[b].total_cmp(&scores[a]).then(b.cmp(a)));
    ids.truncate(SEARCH_DEPTH);
    let mut found = Vec::new();
    for id in ids {
        if let Some(row) = Row::get(db, id)? {
            found.push(row);
        }
    }
    found.sort_by(|a, b| {
        scores[&b.id]
            .total_cmp(&scores[&a.id])
            .then(b.changed.total_cmp(&a.changed))
            .then(b.id.cmp(&a.id))
    });
    Ok(found)
}

fn empty() -> Reply {
    Reply::fields(
        0,
        "note Long-term memory holds nothing yet.",
        json!({"count":0,"memories":[]}),
    )
}

fn changed(id: i64) -> Reply {
    Reply::error(
        1,
        format!("FAIL memory [{id}] changed meanwhile and was kept  -> look at it again"),
    )
}

impl Memory {
    fn list(&self, db: &Connection) -> Result<Reply> {
        let count: i64 = db.query_row("SELECT count(*) FROM memories", [], |r| r.get(0))?;
        if count == 0 {
            return Ok(empty());
        }
        let query = self.values.join(" ");
        let searching = self.action == "search" && self.unused.is_none();
        let mut rows = if searching && !query.trim().is_empty() {
            search(db, &query, count)?
        } else {
            let limit = if searching || self.all || self.unused.is_some() {
                100_000
            } else {
                20
            };
            db.prepare(&format!("{SELECT} ORDER BY changed DESC,id DESC LIMIT ?1"))?
                .query_map([limit], Row::read)?
                .collect::<Result<Vec<_>, _>>()?
        };
        let head = if let Some(days) = self.unused {
            let before = Timestamp::now().as_microsecond() as f64 / 1e6 - days as f64 * 86400.;
            rows.retain(|r| r.used() < before);
            rows.sort_by_cached_key(|r| (time(r.used()), r.id));
            format!(
                "{} of {count} not used in {days} days, longest unused first:",
                rows.len()
            )
        } else if searching {
            if rows.len() >= SEARCH_DEPTH {
                format!(
                    "The best {} of {count} share a word with it (a search reaches that far):",
                    rows.len()
                )
            } else {
                format!(
                    "{} of {count} share a word with it, best match first:",
                    rows.len()
                )
            }
        } else if rows.len() as i64 == count {
            format!("{count} kept, newest first:")
        } else {
            format!(
                "The newest {} of {count} (`--all` lists every one):",
                rows.len()
            )
        };
        let mut lines = vec![head];
        for r in &rows {
            let mut line = r.display();
            if self.unused.is_some() {
                line.push_str(&format!("  last used {}", day(r.used())));
            }
            lines.push(line);
        }
        Ok(Reply::fields(
            0,
            lines.join("\n"),
            json!({"count":count,"memories":rows.iter().map(Row::data).collect::<Vec<_>>()}),
        ))
    }

    pub fn run(&self, p: &Profile, agent: bool) -> Result<Reply> {
        let path = p.state.join("memory.sqlite");
        Ok(self.command(p, &path, agent).unwrap_or_else(|e| {
            Reply::error(
                1,
                format!(
                    "FAIL long-term memory could not be used: {e}  -> check {}",
                    path.display()
                ),
            )
        }))
    }

    fn command(&self, p: &Profile, path: &Path, agent: bool) -> Result<Reply> {
        if self.action == "list" && !self.values.is_empty() {
            return Ok(Reply::error(
                2,
                "FAIL list takes no words  -> jarvis memory search WORDS",
            ));
        }
        if self.topics.is_some() && self.action != "correct" {
            return Ok(Reply::error(
                2,
                "FAIL --topics goes with correct  -> jarvis memory correct 12 \"...\" --topics \"a, b\"",
            ));
        }
        if matches!(self.action.as_str(), "list" | "search") {
            let Some(mut db) = open(path, false)? else {
                return Ok(empty());
            };
            let tx = db.transaction()?;
            return self.list(&tx);
        }
        let correcting = self.action == "correct";
        let mut ids = Vec::new();
        let mut seen = HashSet::new();
        for arg in self
            .values
            .iter()
            .take(if correcting { 1 } else { self.values.len() })
        {
            if arg.is_empty() || !arg.bytes().all(|b| b.is_ascii_digit()) {
                ids.clear();
                break;
            }
            let number = arg.trim_start_matches('0');
            let number = if number.is_empty() { "0" } else { number };
            if seen.insert(number) {
                ids.push(number);
            }
        }
        if ids.is_empty() || correcting && self.values[1..].iter().all(|v| v.trim().is_empty()) {
            return Ok(Reply::error(
                2,
                if correcting {
                    "FAIL correct takes a memory's number and its new text  -> jarvis memory correct 12 \"...\""
                } else {
                    "FAIL forget takes the numbers of the memories  -> jarvis memory forget 12 15"
                },
            ));
        }
        let mut rows = Vec::new();
        let mut missing = Vec::new();
        {
            let db = open(path, false)?;
            for number in ids {
                let row = match (&db, number.parse::<i64>()) {
                    (Some(db), Ok(id)) => Row::get(db, id)?,
                    _ => None,
                };
                if let Some(row) = row {
                    rows.push(row);
                } else {
                    missing.push(format!("[{number}]"));
                }
            }
        }
        if !missing.is_empty() {
            return Ok(Reply::error(
                1,
                format!(
                    "FAIL there is no memory {}  -> jarvis memory",
                    missing.join(", ")
                ),
            ));
        }
        if correcting {
            return self.correct(p, path, rows.remove(0));
        }
        self.forget(p, path, agent, &rows)
    }
    fn forget(&self, p: &Profile, path: &Path, agent: bool, rows: &[Row]) -> Result<Reply> {
        if agent && !self.yes {
            let mut reply = Reply::error(
                2,
                "FAIL forget asks at the terminal, and nobody is there  -> add --yes to forget unasked",
            );
            reply.data["output"] =
                json!(rows.iter().map(Row::display).collect::<Vec<_>>().join("\n"));
            return Ok(reply);
        }
        if !agent {
            for row in rows {
                println!("{}", row.display());
            }
        }
        if !self.yes {
            let what = if rows.len() == 1 {
                "this memory".to_owned()
            } else {
                format!("these {} memories", rows.len())
            };
            print!("Forget {what} for good? [y/N] ");
            io::stdout().flush()?;
            let mut answer = String::new();
            io::stdin().read_line(&mut answer)?;
            if !matches!(answer.trim().to_ascii_lowercase().as_str(), "yes" | "y") {
                return Ok(Reply::message(1, "Nothing was forgotten."));
            }
        }
        // Reopen after the prompt in case another process replaced the entire store.
        let Some(mut db) = open(path, true)? else {
            return Ok(changed(rows[0].id));
        };
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let mut gone = Vec::new();
        let mut errors = Vec::new();
        for row in rows {
            if !row.unchanged(&tx)? {
                errors.push(changed(row.id).human);
                continue;
            }
            tx.execute("DELETE FROM memories WHERE id=?1", [row.id])?;
            gone.push(row.id);
        }
        let count: i64 = tx.query_row("SELECT count(*) FROM memories", [], |r| r.get(0))?;
        tx.commit()?;
        if !gone.is_empty() {
            storage::audit(
                p,
                &json!({"event":"memory_forgotten","ids":gone,"source":"cli"}),
            )?;
        }
        let output = gone
            .iter()
            .map(|id| format!("ok   forgot [{id}]"))
            .collect::<Vec<_>>()
            .join("\n");
        if !errors.is_empty() {
            if !agent && !output.is_empty() {
                println!("{output}");
            }
            return Ok(Reply::error(1, errors.join("\n")));
        }
        Ok(Reply::fields(
            0,
            output,
            json!({"forgotten":gone,"count":count}),
        ))
    }

    fn correct(&self, p: &Profile, path: &Path, mut row: Row) -> Result<Reply> {
        let text = one_line(&self.values[1..].join(" "));
        if text.chars().count() > 300 {
            return Ok(Reply::error(
                2,
                "FAIL a memory takes at most 300 characters",
            ));
        }
        if !text.chars().any(char::is_alphanumeric) {
            return Ok(Reply::error(2, "FAIL a memory needs some words"));
        }
        let mut about = Vec::new();
        if let Some(raw) = &self.topics {
            for topic in raw.split(',').take(6).map(one_line) {
                if topic.chars().count() > 40 {
                    return Ok(Reply::error(2, "FAIL a memory takes at most 40 characters"));
                }
                if !topic.is_empty() && !about.contains(&topic) {
                    about.push(topic);
                }
            }
        }
        for part in std::iter::once(&text).chain(&about) {
            if let Some(why) = secret(part) {
                return Ok(Reply::error(
                    1,
                    format!("FAIL long-term memory never keeps a secret, and {why}"),
                ));
            }
        }
        let Some(mut db) = open(path, true)? else {
            return Ok(changed(row.id));
        };
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        if !row.unchanged(&tx)? {
            return Ok(changed(row.id));
        }
        let key = same(&text);
        let now = Timestamp::now();
        if let Some(known) = tx
            .query_row(
                &format!("{SELECT} WHERE same=?1 AND id!=?2"),
                params![key, row.id],
                Row::read,
            )
            .optional()?
        {
            let mut days: Vec<_> = known
                .recalled
                .split_whitespace()
                .map(str::to_owned)
                .collect();
            days.push(now.strftime("%Y-%m-%d").to_string());
            days.sort();
            days.dedup();
            tx.execute(
                "UPDATE memories SET recalled=?1 WHERE id=?2",
                params![days[days.len().saturating_sub(10)..].join(" "), known.id],
            )?;
            tx.commit()?;
            return Ok(Reply::error(
                1,
                format!(
                    "FAIL memory [{}] already says that; nothing was changed",
                    known.id
                ),
            ));
        }
        let topics = if self.topics.is_some() {
            about.join("\n")
        } else {
            row.topics.clone()
        };
        let old: HashSet<_> = row.topics.lines().map(same).collect();
        row.outside &= key == same(&row.text) || topics.lines().any(|t| old.contains(&same(t)));
        row.text = text;
        row.topics = topics;
        row.changed = now.as_microsecond() as f64 / 1e6;
        tx.execute("UPDATE memories SET text=?1,topics=?2,same=?3,changed=?4,outside=?5,revision=revision+1 WHERE id=?6",
            params![row.text,row.topics,key,row.changed,row.outside,row.id])?;
        tx.commit()?;
        storage::audit(
            p,
            &json!({"event":"memory_corrected","ids":[row.id],"source":"cli"}),
        )?;
        let mut output = format!("ok   memory {}", row.display());
        if row.outside {
            output.push_str("\nnote still marked as saved beside outside text: some of its old words or topics were kept. New words with other topics (`--topics WORDS`, or `--topics ''`) take the mark off.");
        }
        Ok(Reply::fields(0, output, json!({"corrected":row.data()})))
    }
}

fn one_line(text: &str) -> String {
    static HIDDEN: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\p{C}\p{Z}]+").unwrap());
    HIDDEN.replace_all(text, " ").trim().to_owned()
}

fn same(text: &str) -> String {
    text.nfkc()
        .flat_map(char::to_lowercase)
        .collect::<String>()
        .replace('ß', "ss")
        .replace('ς', "σ")
        .split(|c: char| !c.is_alphanumeric())
        .filter(|w| !w.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}

fn secret(text: &str) -> Option<&'static str> {
    static INPUT: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?:^|[|;&])\s*!?\s*(?:[^\s|;&]*/)?sudo\b[^|;&]*?\s(?:--stdin\b|-[a-zA-Z]*S)")
            .unwrap()
    });
    static CODE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[A-Za-z0-9+/_=-]{32,}").unwrap());
    static CARD: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\d(?:[ -]?\d){12,18}").unwrap());
    if storage::redacted(text) != text || INPUT.is_match(text) {
        return Some("it holds a key, a token or a password in an address");
    }
    if CODE.find_iter(text).any(|m| {
        m.as_str().bytes().any(|c| c.is_ascii_digit())
            && m.as_str().bytes().any(|c| c.is_ascii_alphabetic())
    }) {
        return Some("it holds a long key or code");
    }
    for run in CARD.find_iter(text) {
        let mut sum = 0;
        for (index, c) in run
            .as_str()
            .chars()
            .rev()
            .filter(|c| !matches!(c, ' ' | '-'))
            .enumerate()
        {
            let Some(digit) = c.to_digit(10) else {
                return Some("it holds a card number");
            };
            let value = digit * (1 + index % 2) as u32;
            sum += if value > 9 { value - 9 } else { value };
        }
        if sum % 10 == 0 {
            return Some("it holds a card number");
        }
    }
    None
}
