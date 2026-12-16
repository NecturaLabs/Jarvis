//! Read the existing client SQLite database and edit by revision.
use crate::{Profile, Reply, storage};
use anyhow::{Result, bail, ensure};
use chrono::{DateTime, NaiveDate, SecondsFormat, Utc};
use clap::Args;
use rusqlite::{Connection, OpenFlags, params};
use serde_json::{Value, json};

#[derive(Args)]
pub struct Memory {
    #[arg(default_value="list",value_parser=["list","search","forget","correct"])]
    action: String,
    values: Vec<String>,
    #[arg(long,value_parser=clap::value_parser!(u32).range(1..))]
    unused: Option<u32>,
    #[arg(long)]
    all: bool,
    #[arg(long)]
    yes: bool,
    #[arg(long)]
    topics: Option<String>,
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
fn stamp(time: f64) -> String {
    DateTime::<Utc>::from_timestamp(time as i64, 0)
        .unwrap_or_default()
        .to_rfc3339_opts(SecondsFormat::Secs, false)
}
fn words(input: &str) -> Vec<String> {
    input
        .split(|c: char| !c.is_alphanumeric())
        .filter(|s| !s.is_empty())
        .map(str::to_lowercase)
        .collect()
}
impl Row {
    fn used(&self) -> f64 {
        self.recalled
            .split_whitespace()
            .next_back()
            .and_then(|s| NaiveDate::parse_from_str(s, "%Y-%m-%d").ok())
            .and_then(|d| d.and_hms_opt(0, 0, 0))
            .map_or(self.changed, |d| {
                self.changed.max(d.and_utc().timestamp() as f64)
            })
    }
    fn data(&self) -> Value {
        json!({"id":self.id,"text":self.text,"topics":self.topics.lines().collect::<Vec<_>>(),"saved":stamp(self.saved),"changed":stamp(self.changed),"outside":self.outside,"used":stamp(self.used())})
    }
    fn display(&self) -> String {
        let date = &stamp(self.changed)[..10];
        let mut text = format!("[{}] {date}  {}", self.id, self.text);
        if !self.topics.is_empty() {
            text.push_str(&format!("  (topics: {})", self.topics.replace('\n', ", ")));
        }
        if self.outside {
            text.push_str("  (saved beside outside text)");
        }
        text
    }
}
fn read(row: &rusqlite::Row<'_>) -> rusqlite::Result<Row> {
    Ok(Row {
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
impl Memory {
    pub fn run(&self, p: &Profile, agent: bool) -> Result<Reply> {
        let bad = |msg: &str| Ok(Reply::error(2, msg));
        match self.action.as_str() {
            "list" if !self.values.is_empty() => return bad("Use memory search WORDS"),
            "search" | "forget" if self.values.is_empty() => {
                return bad("Missing search words or memory numbers");
            }
            "correct" if self.values.len() < 2 => return bad("Use memory correct ID TEXT"),
            _ => {}
        }
        if self.topics.is_some() && self.action != "correct"
            || self.unused.is_some() && self.action != "list"
        {
            return bad("Invalid memory option for this action");
        }
        let path = p.state.join("memory.sqlite");
        let mutating = matches!(self.action.as_str(), "correct" | "forget");
        if !path.try_exists()? && !mutating {
            return Ok(Reply::fields(
                0,
                "note Long-term memory holds nothing yet.",
                json!({"count":0,"memories":[]}),
            ));
        }
        ensure!(
            path.symlink_metadata()?.is_file(),
            "Expected a private memory file"
        );
        let flags = if mutating {
            OpenFlags::SQLITE_OPEN_READ_WRITE
        } else {
            OpenFlags::SQLITE_OPEN_READ_ONLY
        };
        let mut db = Connection::open_with_flags(path, flags)?;
        ensure!(
            db.query_row("PRAGMA user_version", [], |r| r.get::<_, i64>(0))? == 1,
            "Unsupported memory schema"
        );
        let count: i64 = db.query_row("SELECT count(*) FROM memories", [], |r| r.get(0))?;
        let mut rows=db.prepare("SELECT id,text,topics,saved,changed,outside,recalled,revision FROM memories ORDER BY changed DESC,id DESC LIMIT 100000")?.query_map([],read)?.collect::<Result<Vec<_>,_>>()?;
        if !mutating {
            if let Some(days) = self.unused {
                let before = Utc::now().timestamp() as f64 - f64::from(days) * 86400.;
                rows.retain(|r| r.used() < before);
                rows.sort_by(|a, b| a.used().total_cmp(&b.used()));
            } else if self.action == "search" {
                let terms = words(&self.values.join(" "));
                let rank = |r: &Row| {
                    let tokens = words(&format!("{} {}", r.text, r.topics));
                    terms.iter().filter(|word| tokens.contains(word)).count()
                };
                rows.retain(|r| rank(r) > 0);
                rows.sort_by_cached_key(|r| std::cmp::Reverse(rank(r)));
                rows.truncate(200);
            } else if !self.all {
                rows.truncate(20);
            }
            let mut output = vec![format!("{count} kept, {} shown", rows.len())];
            output.extend(rows.iter().map(Row::display));
            return Ok(Reply::fields(
                0,
                output.join("\n"),
                json!({"count":count,"memories":rows.iter().map(Row::data).collect::<Vec<_>>()}),
            ));
        }
        let mut ids = Vec::new();
        for arg in &self.values {
            let Ok(n) = arg.parse::<i64>() else {
                return bad("Expected a memory number");
            };
            if !ids.contains(&n) {
                ids.push(n);
            }
            if self.action == "correct" {
                break;
            }
        }
        rows.retain(|r| ids.contains(&r.id));
        ensure!(rows.len() == ids.len(), "Unknown memory number");
        if self.action == "forget" && !self.yes {
            if agent {
                return bad("Add --yes to forget memories without prompting");
            }
            for r in &rows {
                eprintln!("{}", r.display());
            }
            if !storage::confirm("Forget these memories?") {
                return bad("No memories removed");
            }
        }
        let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        for r in &rows {
            let current=tx.query_row("SELECT id,text,topics,saved,changed,outside,recalled,revision FROM memories WHERE id=?1",[r.id],read)?;
            ensure!(
                r.data() == current.data() && r.revision == current.revision,
                "Memory changed during review"
            );
        }
        if self.action == "forget" {
            for i in &ids {
                tx.execute("DELETE FROM memories WHERE id=?1", [i])?;
            }
            tx.commit()?;
            storage::audit(
                p,
                &json!({"event":"memory_forgotten","ids":ids,"source":"cli"}),
            )?;
            return Ok(Reply::fields(
                0,
                format!("ok   forgot {} memories", ids.len()),
                json!({"forgotten":ids,"count":count-ids.len() as i64}),
            ));
        }
        let r = &mut rows[0];
        let text = self.values[1..]
            .join(" ")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        let topics = self
            .topics
            .as_deref()
            .map(|s| {
                s.split(',')
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .collect::<Vec<_>>()
                    .join("\n")
            })
            .unwrap_or_else(|| r.topics.clone());
        let same = words(&text).join(" ");
        if text.chars().count() > 300
            || same.is_empty()
            || topics.lines().count() > 6
            || topics.lines().any(|s| s.chars().count() > 40)
        {
            return bad("Invalid memory text or topics");
        }
        let combined = format!("{text} {topics}");
        if storage::redacted(&combined) != combined
            || regex::Regex::new(
                r"(?i)\b(password|secret|token|api[ _-]?key)\b|(?:[0-9][ -]?){13,19}",
            )
            .unwrap()
            .is_match(&combined)
        {
            bail!("Refusing to save sensitive text");
        }
        ensure!(
            !tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM memories WHERE same=?1 AND id!=?2)",
                params![same, r.id],
                |r| r.get::<_, bool>(0)
            )?,
            "An existing memory already says that"
        );
        let time = Utc::now().timestamp_millis() as f64 / 1000.;
        let previous = words(&format!("{} {}", r.text, r.topics));
        let outside = r.outside && words(&combined).iter().any(|s| previous.contains(s));
        tx.execute("UPDATE memories SET text=?1,topics=?2,same=?3,changed=?4,outside=?5,revision=revision+1 WHERE id=?6",params![text,topics,same,time,outside,r.id])?;
        tx.commit()?;
        r.text = text;
        r.topics = topics;
        r.changed = time;
        r.outside = outside;
        storage::audit(
            p,
            &json!({"event":"memory_corrected","ids":ids,"source":"cli"}),
        )?;
        Ok(Reply::fields(
            0,
            format!("ok   memory {}", r.display()),
            json!({"corrected":r.data()}),
        ))
    }
}
