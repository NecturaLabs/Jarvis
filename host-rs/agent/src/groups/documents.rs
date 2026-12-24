//! The reports, plans, notes and code that Jarvis saves in its workspace (`jarvis_host/rustartifacts.py`).
//! The tools that fill in documents are for Jarvis Web alone (`contracts/operations/documents.json`).
//!
//! The model changes only what it was shown whole, and only while the file is still that. What it was
//! shown is known here; the toolbox is told of it with each call, and writes the page of a report.

use std::{
    collections::{BTreeSet, HashMap},
    path::PathBuf,
    sync::{LazyLock, Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use jarvis_contracts::TEXTS;
use jarvis_engine::inert;
use jarvis_gate::Args;
use jarvis_operations::pc;
use jarvis_program::words::fill;
use jarvis_services::Place;
use jarvis_system::until::Until;
use serde_json::{Map, Value, json};

use crate::tool::{Asked, Done, Failed, Group, How, Nobody, OWN};

const CREATES: &str = "artifact_create";
const UPDATES: &str = "artifact_update";
const LISTS: &str = "artifact_list";
const DELETES: &str = "artifact_delete";
/// The toolbox keeps nothing between two of these calls.
const SESSION: &str = "artifacts";
/// For one that hangs: a call takes milliseconds.
const WITHIN: Duration = Duration::from_secs(30);
/// What they are saved in, below the workspace.
const FOLDER: &str = "artifacts";
/// The text of a file.
const ORIGIN: &str = "file";
/// What a report is made from. Its page has it once it is written.
const FIELDS: [&str; 4] = ["status", "facts", "sections", "sources"];

static WRITTEN: LazyLock<Value> = LazyLock::new(|| {
    let files = include_str!("../../../../contracts/files.json");
    let files: Value = serde_json::from_str(files).expect("the words of files are JSON");
    files["written"].clone()
});

/// The parts of one version that the model got, each by its section.
#[derive(Clone, Debug, Default)]
struct Known {
    version: String,
    parts: BTreeSet<(String, u64)>,
}

/// What a call shows, for once the model has got it.
struct Showing {
    path: String,
    text: String,
    known: Known,
    /// How many parts each section of this version has.
    counts: BTreeSet<(String, u64)>,
}

#[derive(Default)]
struct Seen {
    files: HashMap<String, Known>,
    /// By the arguments of its call.
    showing: Vec<(Value, Showing)>,
}

pub struct Documents {
    workspace: Option<PathBuf>,
    seen: Mutex<Seen>,
}

fn text<'a>(value: &'a Value, name: &str) -> &'a str {
    value[name].as_str().unwrap_or_default()
}

/// Every pair of a section and a number: one of its parts, or how many it has.
fn pairs(got: &Value) -> BTreeSet<(String, u64)> {
    let pairs = got.as_array().into_iter().flatten();
    pairs
        .filter_map(|pair| Some((pair[0].as_str()?.to_owned(), pair[1].as_u64()?)))
        .collect()
}

impl Documents {
    pub fn new(values: &Map<String, Value>, place: &Place) -> Self {
        let boundary = pc::boundary(values, place, true);
        Self {
            workspace: boundary.and_then(|boundary| boundary.workspace),
            seen: Mutex::default(),
        }
    }

    fn seen(&self) -> MutexGuard<'_, Seen> {
        self.seen.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Has the toolbox do a call. One that `writes` may have, when it gives no answer.
    fn ask(&self, asked: &Asked<'_>, name: &str, writes: bool) -> Result<Value, Failed> {
        let args = json!(asked.args);
        let known = self.seen().files.get(text(&args, "path")).cloned();
        let setting = json!({
            "workspace": self.workspace,
            "room": asked.desk.limits.tool_text_chars,
            // It changes nothing after this, long before nobody waits for it any more.
            "until": Until::after(WITHIN / 2),
            "known": known.map(|known| json!({"version": known.version, "parts": known.parts})),
        });
        let answer = asked.desk.ask(name, args, setting, WITHIN, SESSION, Nobody);
        let mut said = if writes {
            answer.done(WRITTEN["uncertain"].as_str().unwrap_or_default())
        } else {
            let unopened = TEXTS.at("artifact_tools").at("unopened").words();
            let path = asked.args.get("path").and_then(Value::as_str);
            answer.read(&fill(unopened, &[("path", path.unwrap_or(FOLDER))]))
        }?;
        if said["failed"].is_object() {
            // The model has to see something first. Then the same call may come again.
            let how = match text(&said["failed"], "kind") {
                "incomplete" => How::Nudged,
                _ => How::Failed,
            };
            return Err(Failed::new(how, text(&said["failed"], "text")));
        }
        Ok(said["done"].take())
    }

    /// Notes what the model knows of a page that is made from what it gave.
    fn wrote(&self, path: &str, page: &Value) {
        let sections = page["known"].as_array().into_iter().flatten();
        let sections = sections.filter_map(Value::as_str);
        let known = Known {
            version: text(page, "version").into(),
            parts: sections.map(|name| (name.to_owned(), 0)).collect(),
        };
        self.seen().files.insert(path.into(), known);
    }

    /// Lists what is saved, or shows one of it.
    fn show(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let done = self.ask(asked, LISTS, false)?;
        let path = asked.args.get("path").and_then(Value::as_str);
        let of_files = path.is_some() || done["of_files"] == true;
        if let Some(path) = path {
            let showing = Showing {
                path: path.into(),
                text: text(&done, "text").into(),
                known: Known {
                    version: text(&done, "version").into(),
                    parts: pairs(&done["got"]),
                },
                counts: pairs(&done["counts"]),
            };
            self.seen().showing.push((json!(asked.args), showing));
        }
        Ok(Done {
            origin: if of_files { ORIGIN } else { OWN }.into(),
            note: text(&done, "note").into(),
            ..Done::of(text(&done, "text"))
        })
    }
}

impl Group for Documents {
    fn has(&self, tool: &str) -> bool {
        [CREATES, UPDATES, LISTS, DELETES].contains(&tool)
    }

    fn is_offered(&self, _tool: &str) -> bool {
        self.workspace.is_some()
    }

    /// Binds the whole page of a report or plan. Any other text is saved as it was given.
    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        let mut args = asked.args.clone();
        let is_new = asked.tool.name == CREATES;
        let name = match &*asked.tool.name {
            CREATES => "artifact_made",
            UPDATES => "artifact_changed",
            _ => return Ok(args),
        };
        let page = self.ask(asked, name, false)?;
        let Some(content) = page["content"].as_str() else {
            return Ok(args);
        };
        if is_new {
            self.wrote(text(&page, "path"), &page);
            args.retain(|name, _| !FIELDS.contains(&name.as_str()));
        } else {
            let path = args.get("path").and_then(Value::as_str).unwrap_or_default();
            self.wrote(path, &page);
            args.retain(|name, _| name == "path");
            args.insert("built".into(), page["built"].clone());
        }
        args.insert("content".into(), content.into());
        Ok(args)
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        if asked.tool.name == LISTS {
            return self.show(asked);
        }
        let done = self.ask(asked, &asked.tool.name, true)?;
        Ok(Done::of(text(&done, "text")))
    }

    /// Counts what a call showed as known, once the model got it whole.
    fn delivered(&self, asked: &Asked<'_>, read: &str) -> bool {
        if asked.tool.name != LISTS {
            return false;
        }
        let (mut seen, args) = (self.seen(), json!(asked.args));
        let Some(at) = seen.showing.iter().position(|(of, _)| *of == args) else {
            return false;
        };
        let showing = seen.showing.remove(at).1;
        let whole = format!("<data origin=\"{ORIGIN}\">{}</data>", inert(&showing.text));
        if !read.starts_with(&whole) {
            return false;
        }
        let known = seen.files.entry(showing.path).or_default();
        if known.version != showing.known.version {
            known.version = showing.known.version;
            known.parts.clear();
        }
        known.parts.extend(showing.known.parts);
        let has = |name: &String, part: u64| known.parts.contains(&(name.clone(), part));
        // Without the counts nobody can say that it was all. A page that the model wrote itself has the
        // number 0 for a whole section.
        !showing.counts.is_empty()
            && showing
                .counts
                .iter()
                .all(|(name, count)| has(name, 0) || (1..=*count).all(|part| has(name, part)))
    }
}
