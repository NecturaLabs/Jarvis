//! Inspect and edit the client's own long-term memory: the words of `jarvis memory`.
use crate::{Profile, Reply, storage};
use anyhow::{Result, bail};
use clap::Args;
use jarvis_local::ProfileDir;
use jarvis_memory::{Error, Memory as Kept, New, Read, Saved, Store, rules};
use jiff::{Timestamp, tz::TimeZone};
use serde_json::json;
use std::{
    collections::HashSet,
    io::{self, Write},
    path::Path,
};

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

/// A day where the user is.
fn day(seconds: f64) -> String {
    Timestamp::from_microsecond((seconds * 1e6).round() as i64)
        .unwrap_or(Timestamp::UNIX_EPOCH)
        .to_zoned_datetime(TimeZone::system())
        .date()
        .to_string()
}

fn display(memory: &Kept) -> String {
    let mut text = format!("[{}] {}  {}", memory.id, day(memory.changed), memory.text);
    let mut extras = Vec::new();
    if !memory.topics.is_empty() {
        extras.push(format!("topics: {}", memory.topics.join(", ")));
    }
    if memory.outside {
        extras.push("saved beside outside text".to_owned());
    }
    if !extras.is_empty() {
        text.push_str(&format!("  ({})", extras.join("; ")));
    }
    text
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

/// The memory as the user was shown it, for a change of that one and no other.
fn shown<'a>(memory: &Kept, stamp: &'a str) -> Read<'a> {
    Read {
        revision: Some(memory.revision),
        stamp: Some(stamp),
    }
}

impl Memory {
    fn list(&self, store: Store<'_>) -> Result<Reply> {
        let count = store.count()?;
        if count == 0 {
            return Ok(empty());
        }
        let searching = self.action == "search" && self.unused.is_none();
        let rows = if let Some(days) = self.unused {
            store.unused(days)?
        } else if searching {
            let query = self.values.join(" ");
            let limit = if query.trim().is_empty() {
                rules::KEPT
            } else {
                rules::SEARCH_DEPTH
            };
            store.search(&query, limit, 0)?
        } else {
            store.newest(if self.all { rules::KEPT } else { 20 }, 0)?
        };
        let head = if let Some(days) = self.unused {
            format!(
                "{} of {count} not used in {days} days, longest unused first:",
                rows.len()
            )
        } else if searching {
            if rows.len() >= rules::SEARCH_DEPTH {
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
            let mut line = display(r);
            if self.unused.is_some() {
                line.push_str(&format!("  last used {}", day(r.used())));
            }
            lines.push(line);
        }
        Ok(Reply::fields(
            0,
            lines.join("\n"),
            json!({"count":count,"memories":rows.iter().map(Kept::entry).collect::<Vec<_>>()}),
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
        // The store would go through a link to the folder. This program keeps nothing behind one, its
        // audit log neither, so a memory would be gone with no record of it.
        match ProfileDir::open(&p.state, false) {
            Err(error) if error.kind() != io::ErrorKind::NotFound => {
                bail!("its folder is a link, is behind one or cannot be opened ({error})")
            }
            _ => {}
        }
        if matches!(self.action.as_str(), "list" | "search") {
            return self.list(Store::new(path));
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
        let store = Store::new(path);
        for number in ids {
            let row = match number.parse() {
                Ok(id) => store.get(id)?,
                Err(_) => None,
            };
            match row {
                Some(row) => rows.push(row),
                None => missing.push(format!("[{number}]")),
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
            return self.correct(p, store, &rows[0]);
        }
        self.forget(p, store, agent, &rows)
    }
    fn forget(&self, p: &Profile, store: Store<'_>, agent: bool, rows: &[Kept]) -> Result<Reply> {
        if agent && !self.yes {
            let mut reply = Reply::error(
                2,
                "FAIL forget asks at the terminal, and nobody is there  -> add --yes to forget unasked",
            );
            reply.data["output"] = json!(rows.iter().map(display).collect::<Vec<_>>().join("\n"));
            return Ok(reply);
        }
        if !agent {
            for row in rows {
                println!("{}", display(row));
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
        let mut gone = Vec::new();
        let mut errors = Vec::new();
        for row in rows {
            // Another program may have changed it since it was shown.
            match store.forget(row.id, shown(row, &row.stamp())) {
                Ok(_) => gone.push(row.id),
                Err(Error::Changed(id) | Error::Missing(id)) => errors.push(changed(id).human),
                Err(error) if gone.is_empty() => return Err(error.into()),
                Err(error) => errors.push(format!("FAIL memory [{}] was kept: {error}", row.id)),
            }
        }
        if !gone.is_empty()
            && let Err(why) = store.drop_backup()
        {
            errors.push(format!("FAIL {why}  -> delete that file"));
        }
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
            json!({"forgotten":gone,"count":store.count()?}),
        ))
    }

    fn correct(&self, p: &Profile, store: Store<'_>, row: &Kept) -> Result<Reply> {
        let topics: Option<Vec<_>> = self
            .topics
            .as_ref()
            .map(|raw| raw.split(',').map(str::to_owned).collect());
        let stamp = row.stamp();
        let new = New {
            text: &self.values[1..].join(" "),
            topics: topics.as_deref(),
            replaces: Some((row.id, shown(row, &stamp))),
            ..New::default()
        };
        let row = match store.save(new) {
            Ok(Saved::Replaced(row)) => row,
            Ok(Saved::Known(known)) => {
                let id = known.id;
                let why = format!("FAIL memory [{id}] already says that; nothing was changed");
                return Ok(Reply::error(1, why));
            }
            Ok(Saved::New(_) | Saved::Similar(_)) => unreachable!("a correction adds nothing"),
            Err(Error::Text(why)) => return Ok(Reply::error(2, format!("FAIL {why}"))),
            Err(Error::Secret(why)) => {
                let why = format!("FAIL long-term memory never keeps a secret, and {why}");
                return Ok(Reply::error(1, why));
            }
            Err(Error::Changed(id) | Error::Missing(id)) => return Ok(changed(id)),
            Err(error) => return Err(error.into()),
        };
        let left = store.drop_backup();
        storage::audit(
            p,
            &json!({"event":"memory_corrected","ids":[row.id],"source":"cli"}),
        )?;
        let mut output = format!("ok   memory {}", display(&row));
        if row.outside {
            output.push_str("\nnote still marked as saved beside outside text: some of its old words or topics were kept. New words with other topics (`--topics WORDS`, or `--topics ''`) take the mark off.");
        }
        if let Err(why) = left {
            output.push_str(&format!("\nFAIL {why}  -> delete that file"));
            return Ok(Reply::error(1, output));
        }
        Ok(Reply::fields(0, output, json!({"corrected":row.entry()})))
    }
}
