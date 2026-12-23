//! The files of the user (`pc/rustfiles.py`, `pc/files.py`): listed, searched, read and written. The
//! toolbox judges each path by the `Boundary` that goes with a call, and opens it itself.

use std::{
    path::{Component, Path},
    sync::LazyLock,
    time::Duration,
};

use jarvis_gate::Args;
use jarvis_operations::pc;
use jarvis_program::{pyjson::is_printable, words::fill};
use jarvis_services::Place;
use jarvis_system::until::Until;
use jarvis_tools_pc::boundary::Boundary;
use serde_json::{Map, Value, json};

use crate::tool::{Answer, Asked, Done, Failed, Group, How, Nobody, OWN};

const WRITES: &str = "write_file";
const TOOLS: [&str; 4] = ["list_dir", "search_files", "read_file", WRITES];
/// The toolbox keeps nothing between two of these calls.
const SESSION: &str = "files";
/// For a call that hangs. A search ends by itself long before.
const WITHIN: Duration = Duration::from_secs(60);
/// What a file or its name says is not Jarvis's.
const ORIGIN: &str = "file";

static SAID: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../../contracts/files.json")).expect("its words")
});

fn say(part: &str, what: &str, with: &[(&str, &str)]) -> String {
    fill(SAID[part][what].as_str().unwrap_or_default(), with)
}

pub struct Files {
    /// Where files may be read and written. None when the settings name no such place.
    boundary: Option<Boundary>,
}

impl Files {
    pub fn new(values: &Map<String, Value>, place: &Place) -> Self {
        Self {
            boundary: pc::boundary(values, place, true),
        }
    }

    fn ask(&self, asked: &Asked<'_>, name: &str, args: Value) -> Answer {
        let desk = asked.desk;
        let limit = |name: &str| SAID["limits"][name].as_i64().unwrap_or_default();
        let letters = i64::try_from(desk.limits.tool_text_chars).unwrap_or(i64::MAX);
        let setting = json!({
            "boundary": self.boundary,
            "room": letters - limit("headroom"),
            "shows": true,
        });
        desk.ask(name, args, setting, WITHIN, SESSION, Nobody)
    }

    /// What the toolbox did. It says itself why it did not, and `missing` why there is no answer.
    fn done(answer: Result<Value, Failed>, missing: &str) -> Result<Value, Failed> {
        let mut told = answer.map_err(|failed| match failed.how {
            How::Uncertain => failed,
            _ => Failed::new(failed.how, missing).said_by(ORIGIN, ""),
        })?;
        let failed = &told["failed"];
        let Some(kind) = failed["kind"].as_str() else {
            return Ok(told["done"].take());
        };
        let how = if kind == "refused" {
            How::Refused
        } else {
            How::Failed
        };
        let text = |name: &str| failed[name].as_str().unwrap_or_default();
        Err(Failed::new(how, text("text")).said_by(ORIGIN, text("note")))
    }

    /// Why a call has no answer, in the words for a file that the system does not open.
    fn missing(asked: &Asked<'_>) -> String {
        let (part, what) = match &*asked.tool.name {
            "list_dir" => ("listed", "unopened"),
            "search_files" => ("searched", "unopened"),
            WRITES => ("written", "failed"),
            _ => ("said", "unopened"),
        };
        say(part, what, &[("path", text(asked.args, "path"))])
    }

    /// A file by its name and the folders it is in, to be followed by ear.
    fn spoken(&self, path: &Path) -> String {
        let shown = match &self.boundary {
            Some(boundary) => boundary.show(path.parent().unwrap_or(path)),
            None => String::new(),
        };
        let last = path.components().next_back();
        let last = last.filter(|last| matches!(last, Component::Normal(_) | Component::ParentDir));
        let name = last.map_or("".into(), |last| last.as_os_str().to_string_lossy());
        let name = printable(&name);
        if path.is_absolute() && shown == "~" {
            return say("summary", "at_home", &[("name", &name)]);
        }
        if name.is_empty() && path.is_relative() {
            return say("summary", "unnamed", &[]);
        }
        let folders = if path.is_absolute() {
            shown.strip_prefix("~/").unwrap_or(&shown)
        } else {
            path.parent().and_then(Path::to_str).unwrap_or_default()
        };
        let parts = folders.split('/').filter(|part| !matches!(*part, "" | "."));
        let parts = parts.rev().map(printable);
        let names: Vec<_> = std::iter::once(name).chain(parts).collect();
        names.join(&say("summary", "in", &[]))
    }
}

fn text<'a>(args: &'a Args, name: &str) -> &'a str {
    args.get(name).and_then(Value::as_str).unwrap_or_default()
}

/// A name with its control characters marked, so that it adds no line.
fn printable(name: &str) -> String {
    let most = SAID["limits"]["preview"].as_u64().unwrap_or_default();
    let most = usize::try_from(most).unwrap_or(usize::MAX);
    let letters = name.chars().map(|letter| match letter {
        '\t' => ' ',
        letter if is_printable(letter) => letter,
        _ => '\u{fffd}',
    });
    let letters: Vec<char> = letters.collect();
    if letters.len() <= most {
        return letters.into_iter().collect();
    }
    let start = letters.into_iter().take(most - 1);
    start.chain(['…']).collect()
}

/// Names as they are said in a list: "a", "a and b", "a, b and c".
fn listed(names: &[String]) -> String {
    match names {
        [] => String::new(),
        [name] => name.clone(),
        [names @ .., last] => format!("{} and {last}", names.join(", ")),
    }
}

impl Group for Files {
    fn has(&self, tool: &str) -> bool {
        TOOLS.contains(&tool)
    }

    /// Finds the file that a write goes to, the folders it makes and the file it changes.
    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        if asked.tool.name != WRITES {
            return Ok(asked.args.clone());
        }
        let missing = Self::missing(asked);
        let answer = self.ask(asked, "bind_file", json!(asked.args));
        let bound = Self::done(answer.read(&missing), &missing)?;
        let mut args = asked.args.clone();
        args.extend(bound.as_object().into_iter().flatten().map(own));
        Ok(args)
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let missing = Self::missing(asked);
        let mut args = json!(asked.args);
        let answer = if asked.tool.name == WRITES {
            // Nothing is written after this, long before nobody waits for the answer any more.
            args["until"] = json!(Until::after(WITHIN / 2));
            let uncertain = say("written", "uncertain", &[]);
            self.ask(asked, WRITES, args).done(&uncertain)
        } else {
            self.ask(asked, &asked.tool.name, args).read(&missing)
        };
        let mut done = Self::done(answer, &missing)?;
        let entries = done["entries"].take();
        let look = done["look"].take();
        let text = |name: &str| done[name].as_str().unwrap_or_default().to_owned();
        Ok(Done {
            origin: if asked.tool.name == WRITES {
                OWN
            } else {
                ORIGIN
            }
            .into(),
            spoken: text("spoken"),
            note: text("note"),
            prose: text("prose"),
            is_truncated: done["truncated"] == true,
            entries: serde_json::from_value(entries).unwrap_or_default(),
            looks: serde_json::from_value(look).into_iter().collect(),
            ..Done::of(text("text"))
        })
    }

    /// What a write does, as a sentence that can be followed by ear: no whole path, no size.
    fn summary(&self, asked: &Asked<'_>) -> String {
        if asked.tool.name != WRITES {
            return asked.tool.summary(asked.args).unwrap_or_default();
        }
        let path = Path::new(text(asked.args, "path"));
        let how = match text(asked.args, "mode") {
            how @ ("edit" | "replace" | "append") => how,
            _ => "create",
        };
        let mut said = say("summary", how, &[("file", &self.spoken(path))]);
        let made = asked.args.get("new_folders").and_then(Value::as_u64);
        let made = made.filter(|_| how != "edit" && path.is_absolute());
        let made = usize::try_from(made.unwrap_or_default()).unwrap_or_default();
        let folders = path.ancestors().skip(1).take(made);
        let folders = folders.filter_map(|folder| Some(folder.file_name()?.to_string_lossy()));
        let mut names: Vec<String> = folders.map(Into::into).collect();
        names.reverse();
        if made > 0 {
            let what = if made == 1 { "folder" } else { "folders" };
            said += &say("summary", what, &[("names", &listed(&names))]);
        }
        said
    }
}

fn own((name, value): (&String, &Value)) -> (String, Value) {
    (name.clone(), value.clone())
}
