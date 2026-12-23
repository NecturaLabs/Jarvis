//! `jarvisctl memory`: the user lists, searches, corrects and forgets long-term memory
//! (`jarvis/longterm/cli.py`).
//!
//! The file is opened for one call at a time, so it works while Jarvis runs, whichever language
//! keeps the memories there. A change is never left to Python once it was begun.

use std::{
    io::{self, BufRead as _, Write as _},
    path::{Path, PathBuf},
    process::ExitCode,
};

use jarvis_local::auditlog::{AuditLog, Rules};
use jarvis_memory::{
    Error, Memory, New, Read, Saved, Store,
    rules::{KEPT, SEARCH_DEPTH},
};
use jarvis_services::Place;
use jarvis_settings::words::strip;
use jiff::{Timestamp, tz::TimeZone};
use serde_json::{Map, Value, json};

use crate::{
    agent,
    door::Answer,
    forget::marked,
    journal::takes_colour,
    line::{Asked, LINE, filled},
    status::{self, Settings},
};

/// Does it, or leaves it to Python before anything is said.
pub fn answer(asked: &Asked, agent: bool, place: &Place) -> Option<Answer> {
    let words = asked.values("values");
    let days: Vec<u32> = asked
        .values("--unused")
        .iter()
        .map(days)
        .collect::<Option<_>>()?;
    let topics = asked.value("--topics");
    let work = match asked.value("action") {
        Some("forget" | "correct")
            if topics.is_some() && asked.value("action") == Some("forget") =>
        {
            Work::Wrong("topics_alone")
        }
        Some("forget") => numbers(&words)?.map_or(Work::Wrong("forget_numbers"), |ids| {
            Work::Forget(ids, asked.has("--yes"))
        }),
        Some("correct") => {
            let (id, text) = words.split_at(words.len().min(1));
            let text = text.join(" ");
            match numbers(id)?.as_deref() {
                Some(&[id]) if !strip(&text).is_empty() => {
                    let topics = topics
                        .map(|topics| topics.split(',').map(|one| strip(one).to_owned()).collect());
                    Work::Correct(id, text, topics)
                }
                _ => Work::Wrong("correct_what"),
            }
        }
        action => match days.last() {
            _ if action != Some("search") && !words.is_empty() => Work::Wrong("list_words"),
            _ if topics.is_some() => Work::Wrong("topics_alone"),
            Some(&days) => Work::Unused(days),
            None if action == Some("search") => Work::Search(words.join(" ")),
            None if asked.has("--all") => Work::Newest(KEPT),
            None => Work::Newest(LINE.memory.newest),
        },
    };
    let changes = matches!(work, Work::Forget(..) | Work::Correct(..));
    let (audit, notes) = if changes {
        rules(place)?
    } else {
        Default::default()
    };
    let state = Path::new(&place.state);
    let file = state.join("memory.sqlite");
    // The user's own folders may be reached by a link, as when they lie on another drive. Where they
    // are is looked up once, for the memories and the audit log.
    let state = state.canonicalize().unwrap_or_else(|_| state.to_owned());
    let mut call = Call {
        store: Store::new(&state.join("memory.sqlite")),
        state,
        file,
        audit,
        notes,
        agent,
        fields: Map::new(),
        errors: Vec::new(),
        lines: Vec::new(),
    };
    if changes {
        return Some(Answer::Goes(Box::new(move || {
            let code = call.end(work);
            call.close(code)
        })));
    }
    // What only reads is done before a word is said, so that Python can still take over.
    let code = call.end(work);
    Some(Answer::Goes(Box::new(move || call.close(code))))
}

/// What is asked for.
enum Work {
    /// The call is wrong, and this says why.
    Wrong(&'static str),
    Newest(usize),
    Search(String),
    Unused(u32),
    /// Those with these numbers, `true` without asking.
    Forget(Vec<i64>, bool),
    /// The number, the new words, and the topics when other ones are given.
    Correct(i64, String, Option<Vec<String>>),
}

/// A number of days as it is mostly written. Python reads the others, or says what is wrong.
fn days(word: &&str) -> Option<u32> {
    let plain = word.len() <= 6 && word.bytes().all(|one| one.is_ascii_digit());
    word.parse().ok().filter(|&days| plain && days > 0)
}

/// The numbers of memories, without repeats: `Some(None)` when one of the words is no number, `None`
/// when one is larger than any memory's.
fn numbers(words: &[&str]) -> Option<Option<Vec<i64>>> {
    let is_number = |word: &&str| !word.is_empty() && word.bytes().all(|one| one.is_ascii_digit());
    if words.is_empty() || !words.iter().all(is_number) {
        return Some(None);
    }
    let mut ids = Vec::new();
    for word in words {
        let id = word.parse().ok()?;
        if !ids.contains(&id) {
            ids.push(id);
        }
    }
    Some(Some(ids))
}

/// How the audit log is kept, and what there is to say about the settings. `None` when Python has to
/// say it.
fn rules(place: &Place) -> Option<(Rules, Vec<String>)> {
    let Settings { values, notes } = status::settings(place)?;
    Some((kept_by(&values)?, notes))
}

/// How the settings have the audit log kept.
pub fn kept_by(values: &Map<String, Value>) -> Option<Rules> {
    let privacy = values.get("privacy")?;
    Some(Rules {
        keep_days: privacy["keep_days"].as_u64()?.try_into().ok()?,
        digest: privacy["audit_text"] == "digest",
    })
}

fn said(name: &str, about: &[(&str, &str)]) -> String {
    filled(&LINE.memory.said[name], about)
}

/// The day of a time, in the user's own time zone.
fn day(at: f64) -> String {
    let at = Timestamp::from_microsecond((at * 1e6).round_ties_even() as i64).unwrap_or_default();
    at.to_zoned_datetime(TimeZone::system()).date().to_string()
}

fn line(memory: &Memory) -> String {
    let mut extras = Vec::new();
    if !memory.topics.is_empty() {
        extras.push(said("topics", &[("topics", &memory.topics.join(", "))]));
    }
    if memory.outside {
        extras.push(said("outside", &[]));
    }
    let about = [
        ("id", &*memory.id.to_string()),
        ("day", &*day(memory.changed)),
        ("text", &*memory.text),
    ];
    let mut line = said("line", &about);
    if !extras.is_empty() {
        line += &said("extras", &[("extras", &extras.join("; "))]);
    }
    line
}

/// How a call ends: why nothing more was done, or the code of what was.
type Done = Result<u8, Error>;

struct Call {
    state: PathBuf,
    /// The file as the user knows it.
    file: PathBuf,
    store: Store<'static>,
    audit: Rules,
    /// What there is to say about the settings, until it is said.
    notes: Vec<String>,
    /// Whether the answer is one line of JSON.
    agent: bool,
    /// What an agent is told.
    fields: Map<String, Value>,
    errors: Vec<String>,
    /// What people are told, until it is shown.
    lines: Vec<String>,
}

impl Call {
    /// Does the work and says what stopped it. The code is the command's.
    fn end(&mut self, work: Work) -> u8 {
        let done = match work {
            Work::Wrong(name) => {
                self.wrong(name, &[]);
                Ok(2)
            }
            Work::Newest(most) => self.newest(most),
            Work::Search(words) => self.search(&words),
            Work::Unused(days) => self.unused(days),
            Work::Forget(ids, unasked) => self.forget(&ids, unasked),
            Work::Correct(id, text, topics) => self.correct(id, &text, topics.as_deref()),
        };
        done.unwrap_or_else(|why| {
            let file = self.file.to_string_lossy().into_owned();
            self.wrong("cannot_use", &[("why", &why.to_string()), ("file", &file)]);
            1
        })
    }

    /// Shows what was not shown yet.
    fn close(mut self, code: u8) -> ExitCode {
        let shown = if self.agent {
            let fields = if code == 0 { self.fields } else { Map::new() };
            let answer = agent::told("memory", fields, &self.errors, code);
            io::stdout().write_all(answer.as_bytes())
        } else {
            self.show()
        };
        match shown {
            Ok(()) => ExitCode::from(code),
            Err(_) => ExitCode::FAILURE,
        }
    }

    /// Writes to people what there is to say so far.
    fn show(&mut self) -> io::Result<()> {
        let lines = std::mem::take(&mut self.lines);
        if self.agent || lines.is_empty() {
            return Ok(());
        }
        io::stdout().write_all((lines.join("\n") + "\n").as_bytes())
    }

    fn say(&mut self, line: String) {
        self.lines.push(line);
    }

    fn good(&mut self, what: &str) {
        let mark = marked("ok", "32", takes_colour(&io::stdout()));
        self.say(format!("{mark} {what}"));
    }

    fn note(&mut self, what: &str) {
        let mark = marked("note", "36", takes_colour(&io::stdout()));
        self.say(format!("{mark} {what}"));
    }

    /// Says what is wrong, and what to do about it.
    fn fail(&mut self, what: &str, fix: Option<&str>) {
        let fix = fix.map(|fix| format!("  -> {fix}")).unwrap_or_default();
        if self.agent {
            self.errors.push(format!("FAIL {what}{fix}"));
            return;
        }
        // In the order it happened, where both go to the same place.
        let _ = self.show();
        let mark = marked("FAIL", "1;31", takes_colour(&io::stderr()));
        let _ = writeln!(io::stderr(), "{mark} {what}{fix}");
    }

    fn wrong(&mut self, name: &str, about: &[(&str, &str)]) {
        let fix = said(&format!("{name}_fix"), about);
        self.fail(&said(name, about), Some(&fix));
    }

    fn newest(&mut self, most: usize) -> Done {
        let count = self.store.count()?;
        let found = self.store.newest(most, 0)?;
        let name = if found.len() as i64 == count {
            "all"
        } else {
            "newest"
        };
        Ok(self.list(name, count, &[], &found, line))
    }

    fn search(&mut self, words: &str) -> Done {
        let count = self.store.count()?;
        let found = self.store.search(words, KEPT, 0)?;
        let whole = found.len() >= SEARCH_DEPTH;
        let name = if whole { "search_whole" } else { "search" };
        Ok(self.list(name, count, &[], &found, line))
    }

    fn unused(&mut self, days: u32) -> Done {
        let count = self.store.count()?;
        let found = self.store.unused(days.into())?;
        let used = |one: &Memory| line(one) + &said("last_used", &[("day", &day(one.used()))]);
        let days = days.to_string();
        Ok(self.list("unused", count, &[("days", &days)], &found, used))
    }

    fn list(
        &mut self,
        name: &str,
        count: i64,
        about: &[(&str, &str)],
        found: &[Memory],
        line: impl Fn(&Memory) -> String,
    ) -> u8 {
        let memories: Vec<_> = found.iter().map(Memory::entry).collect();
        self.fields.insert("count".into(), count.into());
        self.fields.insert("memories".into(), memories.into());
        if count == 0 {
            self.note(&said("nothing", &[]));
            return 0;
        }
        let (many, count) = (found.len().to_string(), count.to_string());
        let mut all = vec![("found", &*many), ("count", &*count)];
        all.extend(about);
        self.say(said(name, &all));
        self.lines.extend(found.iter().map(line));
        0
    }

    fn forget(&mut self, ids: &[i64], unasked: bool) -> Done {
        let (mut kept, mut missing) = (Vec::new(), Vec::new());
        for &id in ids {
            match self.store.get(id)? {
                Some(memory) => kept.push(memory),
                None => missing.push(format!("[{id}]")),
            }
        }
        if !missing.is_empty() {
            self.wrong("missing", &[("ids", &missing.join(", "))]);
            return Ok(1);
        }
        self.lines.extend(kept.iter().map(line));
        if !unasked {
            if self.agent {
                self.wrong("nobody", &[]);
                return Ok(2);
            }
            // A yes is for what was shown.
            if !self.agreed(kept.len()).unwrap_or(false) {
                self.say(said("not_forgotten", &[]));
                return Ok(1);
            }
        }
        let mut gone = Vec::new();
        let done = self.drop_each(&kept, &mut gone);
        let mut whole = gone.len() == kept.len();
        if !gone.is_empty() {
            whole &= !self.copy_stays();
            whole &= self.note_change("memory_forgotten", &gone);
        }
        done?;
        self.fields.insert("forgotten".into(), gone.into());
        let count = self.store.count()?;
        self.fields.insert("count".into(), count.into());
        Ok(u8::from(!whole))
    }

    /// Asks once at the terminal.
    fn agreed(&mut self, count: usize) -> io::Result<bool> {
        let name = if count == 1 { "one" } else { "several" };
        let what = said(name, &[("count", &count.to_string())]);
        self.show()?;
        let mut out = io::stdout();
        out.write_all(said("ask", &[("what", &what)]).as_bytes())?;
        out.flush()?;
        let mut typed = Vec::new();
        io::stdin().lock().read_until(b'\n', &mut typed)?;
        let typed = String::from_utf8_lossy(&typed).to_lowercase();
        Ok(LINE.memory.yes.iter().any(|yes| yes == strip(&typed)))
    }

    /// Forgets each memory that still is the one shown. `gone` gets those that are.
    fn drop_each(&mut self, kept: &[Memory], gone: &mut Vec<i64>) -> Result<(), Error> {
        for memory in kept {
            let id = memory.id.to_string();
            let stamp = memory.stamp();
            match self.store.forget(memory.id, shown(memory, &stamp)) {
                Ok(_) => {
                    gone.push(memory.id);
                    self.good(&said("forgot", &[("id", &id)]));
                }
                Err(Error::Missing(_) | Error::Changed(_)) => self.wrong("changed", &[("id", &id)]),
                Err(why) => return Err(why),
            }
        }
        Ok(())
    }

    fn correct(&mut self, id: i64, text: &str, topics: Option<&[String]>) -> Done {
        let number = id.to_string();
        let Some(old) = self.store.get(id)? else {
            self.wrong("missing", &[("ids", &format!("[{number}]"))]);
            return Ok(1);
        };
        let stamp = old.stamp();
        let saved = self.store.save(New {
            text,
            topics,
            outside: false,
            replaces: Some((id, shown(&old, &stamp))),
            separate: false,
        });
        let kept = match saved {
            Ok(Saved::New(kept) | Saved::Replaced(kept)) => kept,
            Ok(Saved::Known(kept)) => {
                self.fail(&said("known", &[("id", &kept.id.to_string())]), None);
                return Ok(1);
            }
            Err(Error::Secret(why)) => {
                self.fail(&said("secret", &[("why", why)]), None);
                return Ok(1);
            }
            Err(Error::Text(why)) => {
                self.fail(&why, None);
                return Ok(2);
            }
            // No correction is asked about another that is close to it.
            Err(Error::Missing(_) | Error::Changed(_)) | Ok(Saved::Similar(_)) => {
                self.wrong("changed", &[("id", &number)]);
                return Ok(1);
            }
            Err(why) => return Err(why),
        };
        let noted = self.note_change("memory_corrected", &[kept.id]);
        self.good(&said("corrected", &[("line", &line(&kept))]));
        if kept.outside {
            self.note(&said("mark_stays", &[]));
        }
        self.fields.insert("corrected".into(), kept.entry());
        Ok(u8::from(self.copy_stays() || !noted))
    }

    /// Says when a copy from before could not be deleted, which may hold what is gone.
    fn copy_stays(&mut self) -> bool {
        let left = self.store.drop_backup();
        if let Err(why) = &left {
            self.fail(why, Some(&said("copy_fix", &[])));
        }
        left.is_err()
    }

    /// Notes a change in the audit log, by number only, and says when it could not.
    fn note_change(&mut self, event: &str, ids: &[i64]) -> bool {
        // Only this needs the settings.
        for note in std::mem::take(&mut self.notes) {
            if self.agent {
                self.errors.push(note);
            } else {
                let _ = writeln!(io::stderr(), "{note}");
            }
        }
        let log = AuditLog {
            state: &self.state,
            rules: self.audit,
        };
        let noted = log.record(&json!({"event": event, "source": "cli", "ids": ids}));
        if let Err(why) = &noted {
            self.fail(&said("no_audit", &[("why", &why.to_string())]), None);
        }
        noted.is_ok()
    }
}

/// Holds a change to the memory as it was read.
fn shown<'a>(memory: &Memory, stamp: &'a str) -> Read<'a> {
    Read {
        revision: Some(memory.revision),
        stamp: Some(stamp),
    }
}
