//! What the user allows in one request, and what the tools saw of its work.
//!
//! A todo or an answer never enters this record.

use std::{
    collections::HashSet,
    os::unix::fs::MetadataExt as _,
    path::{Component, Path, PathBuf},
};

use jarvis_agent::tool::Done;
use jarvis_contracts::{CHOICES, Json, LIMITS};
use jarvis_gate::{
    Args, Request,
    web::{
        Task,
        allow::{self, Work},
        instruction,
    },
};
use jarvis_operations::Operation;
use jarvis_settings::folders::real;
use serde_json::{Value, json};

use super::{
    edits::Edits,
    refused::{No, Why},
    tree,
};
use crate::release;

const GATE: Json = Json::new(include_str!("../../../../contracts/gate.json"));
const REFUSED: Json = GATE.at("web").at("refused");
/// What an earlier check of the words found that still holds when the next one does not finish.
const KEPT: [&str; 8] = GATE.at("web").at("kept").list();
pub const WRITERS: [&str; 10] = CHOICES.at("web_writers").list();
/// They change nothing that outlives the request.
const TRANSIENT: [&str; 5] = CHOICES.at("web_transient").list();
const LARGEST_ARTIFACT: usize = LIMITS.at("artifact").at("bytes").whole();
const MOST_PARTS: u64 = LIMITS.at("artifact").at("parts").whole() as u64;
const MOST_EFFECTS: usize = 256;
/// The argument with the notes that saving another one would push out.
const DROPS: &str = "drops";
const PREVIEWS: &str = "browser_preview";
const ACTS: &str = "browser_act";
const SHOWS: &str = "browser_screenshot";

/// What the server's check says of the user's words.
pub struct Scoped {
    pub label: String,
    pub task: Task,
}

/// Has the server check what the user's words allow. An error when the request ended first.
pub type Ask<'a> = &'a mut dyn FnMut() -> Result<Scoped, No>;
/// Has a call done by who knows how.
pub type Run<'a> = &'a mut dyn FnMut(&Args) -> Result<Done, No>;

/// A call as this record sees it.
#[derive(Clone, Copy)]
pub struct Call<'a> {
    pub tool: &'a Operation,
    pub args: &'a Args,
    pub request: &'a Request,
}

/// The parts of an artifact that came so far.
struct Parts {
    of: String,
    next: u64,
    text: String,
}

/// The page that was looked at last.
#[derive(Default)]
struct Preview {
    path: String,
    /// The state of its folder, empty when that is not known.
    stamp: String,
    /// A command serves it, so it always shows what is there now.
    is_live: bool,
}

/// One request's work.
pub struct Record {
    pub edits: Edits,
    pub work: Work,
    /// How often the user's words changed.
    pub generation: u64,
    /// Nobody knows what the last action did.
    pub is_pending: bool,
    /// When the request began, if others change files too.
    began: Option<i64>,
    outputs: HashSet<PathBuf>,
    parts: Option<Parts>,
    preview: Preview,
    effects: usize,
}

fn word<'a>(args: &'a Args, name: &str) -> &'a str {
    args.get(name).and_then(Value::as_str).unwrap_or_default()
}

pub fn refused(name: &str) -> No {
    No::refused(REFUSED.at(name).words(), "")
}

fn is_up(part: Component<'_>) -> bool {
    part == Component::ParentDir
}

/// The file that a writer names, below the workspace.
fn destination(tool: &str, args: &Args) -> String {
    match tool {
        "artifact_create" => jarvis_tools_artifacts::new_path(args),
        "artifact_update" | "artifact_delete" | "workspace_download" | "write_file" => {
            word(args, "path").into()
        }
        _ => word(args, "output").into(),
    }
}

impl Record {
    pub fn new(edits: Edits, began: Option<i64>) -> Self {
        let work = Work {
            root: edits.root.to_string_lossy().into_owned(),
            ..Work::default()
        };
        Self {
            edits,
            work,
            generation: 0,
            is_pending: false,
            began,
            outputs: HashSet::new(),
            parts: None,
            preview: Preview::default(),
            effects: 0,
        }
    }

    fn root(&self) -> &Path {
        &self.edits.root
    }

    /// The user added words, so what they allow is asked again. What they ruled out holds until then.
    pub fn words_added(&mut self) {
        self.parts = None;
        self.generation += 1;
        self.work
            .task
            .0
            .retain(|name, _| KEPT.contains(&name.as_str()));
    }

    /// What the server says that the words allow.
    pub fn scope(&mut self, ask: Ask<'_>) -> Result<String, No> {
        let Scoped { label, task } = ask()?;
        self.work.task = task;
        Ok(label)
    }

    /// Whether the entry file of a page was written by this request, or changed since it began: the engine
    /// writes files itself.
    pub fn changed_output(&self, folder: &str) -> bool {
        let file = self.root().join(folder).join(release::PAGE);
        let touched = || file.metadata().ok().map(|info| info.ctime());
        self.outputs.contains(&file)
            || self
                .began
                .zip(touched())
                .is_some_and(|(began, touched)| touched >= began)
    }

    // --- calls ----------------------------------------------------------------------------------

    /// Has a call done and notes what came of it.
    pub fn call(&mut self, call: Call<'_>, run: Run<'_>) -> Result<Done, No> {
        let name = &*call.tool.name;
        if name == "remember" {
            let (request, args) = (call.request, call.args);
            return match instruction::refuses(request, args, DROPS) {
                Some(why) => Err(No::refused(why, "")),
                None => run(args),
            };
        }
        let has_effect = call.tool.side_effect && !TRANSIENT.contains(&name);
        let mut args = call.args.clone();
        if WRITERS.contains(&name) {
            self.allow(name, &args)?;
        }
        let in_parts = args.contains_key("part") || args.contains_key("more");
        if in_parts && matches!(name, "artifact_create" | "artifact_update") {
            let Some(text) = self.assembled(name, &args)? else {
                let part = &args["part"];
                let text = format!("Buffered part {part} for this request. Nothing saved yet.");
                return Ok(Done::of(text));
            };
            args.insert("content".into(), text.into());
        }
        if has_effect {
            if self.is_pending || self.effects >= MOST_EFFECTS {
                return Err(refused("unsure"));
            }
            self.is_pending = true;
        }
        let done = self.performed(name, &args, run);
        // What a fault left behind, nobody knows either.
        if has_effect && !matches!(&done, Err(no) if matches!(no.why, Why::Uncertain | Why::Broken))
        {
            self.is_pending = false;
        }
        let done = done?;
        self.effects += usize::from(has_effect);
        Ok(done)
    }

    fn allow(&mut self, name: &str, args: &Args) -> Result<(), No> {
        self.work.reviews = !self.edits.reviews.is_empty();
        let allowed = self.work.allow(name, args);
        let refused = |allow::No { text, reason }| No::new(Why::Refused, text, reason);
        allowed.map_err(refused)
    }

    /// Puts the parts of an artifact together. None when more of them are to come.
    fn assembled(&mut self, name: &str, args: &Args) -> Result<Option<String>, No> {
        let mut same = args.clone();
        for part in ["part", "more", "content", "review"] {
            same.remove(part);
        }
        same.sort_keys();
        let of = json!([name, same]).to_string();
        let began = self.parts.as_ref();
        let (next, is_same) = began.map_or((1, true), |parts| (parts.next, parts.of == of));
        if args.get("part").and_then(Value::as_u64) != Some(next) || !is_same {
            let text = format!("Send part {next} for the same artifact.");
            return Err(No::refused(text, ""));
        }
        let before = began.map_or("", |parts| &parts.text);
        let text = [before, word(args, "content")].concat();
        if text.len() > LARGEST_ARTIFACT || text.contains('\0') {
            let text = "Use at most 256 KiB of UTF-8 text without nulls.";
            return Err(No::refused(text, ""));
        }
        if args.get("more") != Some(&Value::Bool(true)) {
            return Ok(Some(text));
        }
        if next == MOST_PARTS {
            return Err(No::refused("Part 64 must finish the artifact.", ""));
        }
        let next = next + 1;
        self.parts = Some(Parts { of, next, text });
        Ok(None)
    }

    fn performed(&mut self, name: &str, args: &Args, run: Run<'_>) -> Result<Done, No> {
        if WRITERS.contains(&name) {
            let done = if name.starts_with("artifact_") {
                Done::of(self.edits.write(name, args)?)
            } else {
                self.edits.check_document(args)?;
                run(args)?
            };
            if args.contains_key("part") {
                self.parts = None;
            }
            if done.is_ok {
                self.written(&destination(name, args));
            }
            return Ok(done);
        }
        if name == PREVIEWS {
            return self.opened(args, run);
        }
        let is_private = args.get("private_preview") == Some(&Value::Bool(true));
        if (name == ACTS || (name == SHOWS && is_private)) && !self.is_current() {
            let text = "The workspace changed. Reopen the current build.";
            return Err(No::refused(text, ""));
        }
        run(args)
    }

    // --- files ----------------------------------------------------------------------------------

    fn written(&mut self, path: &str) {
        self.outputs.insert(self.root().join(path));
    }

    /// Notes what became of a download that the server made in the place of a tool here.
    pub fn fetched(&mut self, path: &str, how: &str) {
        match how {
            "saved" => self.written(path),
            "unsure" => self.is_pending = true,
            _ => {}
        }
    }

    // --- the preview ----------------------------------------------------------------------------

    fn preview_folder(&self) -> &str {
        site_folder(&self.preview.path)
    }

    /// Whether the page that this request looked at last is another than the one in `folder`.
    pub fn looked_beside(&self, folder: &str) -> bool {
        !self.preview.path.is_empty() && self.preview_folder() != folder
    }

    /// The state of the previewed page's folder, or of the workspace when it is none.
    fn preview_stamp(&self) -> String {
        let root = self.root();
        let path = root.join(&self.preview.path);
        if !path.starts_with(root) || path.components().any(is_up) || real(&path) != path {
            return String::new();
        }
        let folder = if path.is_file() {
            path.parent().unwrap_or(root)
        } else {
            &path
        };
        let folder = if folder.is_dir() { folder } else { root };
        tree::stamp(folder).unwrap_or_default()
    }

    /// Whether the preview shows what is there now.
    fn is_current(&self) -> bool {
        self.preview.is_live
            || !self.preview.stamp.is_empty() && self.preview.stamp == self.preview_stamp()
    }

    fn opened(&mut self, args: &Args, run: Run<'_>) -> Result<Done, No> {
        self.preview = Preview::default();
        if !word(args, "task").is_empty() {
            let page = run(args)?;
            self.preview.is_live = page.is_ok && page.observed.is_some();
            return Ok(page);
        }
        self.preview.path = word(args, "path").into();
        let stamp = self.preview_stamp();
        let page = run(args)?;
        if page.is_ok && page.observed.is_some() && stamp == self.preview_stamp() {
            self.preview.stamp = stamp;
        }
        Ok(page)
    }
}

/// The folder of a page, as a site names it.
pub fn site_folder(path: &str) -> &str {
    let path = path.strip_prefix("/workspace/").unwrap_or(path);
    let path = path
        .strip_prefix("./")
        .unwrap_or(path)
        .trim_end_matches('/');
    path.strip_suffix("/index.html").unwrap_or(path)
}

#[cfg(test)]
pub(super) mod tests;
