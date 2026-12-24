//! What the user allows in one request, and what the tools saw of its work.
//!
//! A todo or an answer never enters this record.

mod checks;

use std::{
    collections::{BTreeSet, HashSet},
    os::unix::fs::MetadataExt as _,
    path::{Component, Path, PathBuf},
};

use jarvis_agent::tool::Done;
use jarvis_contracts::{CHOICES, Json, LIMITS, TEXTS};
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
use jarvis_system::inside::Inside;
use serde_json::{Value, json};

use self::checks::{Check, State};
use super::{
    edits::Edits,
    refused::{No, Why},
    tree,
};
use crate::release;

const GATE: Json = Json::new(include_str!("../../../../contracts/gate.json"));
const REFUSED: Json = GATE.at("web").at("refused");
const KNOWN: Json = TEXTS.at("receipt").at("known");
/// What an earlier check of the words found that still holds when the next one does not finish.
const KEPT: [&str; 8] = GATE.at("web").at("kept").list();
pub const WRITERS: [&str; 10] = CHOICES.at("web_writers").list();
const CHECKS: [&str; 3] = ["browser_preview", "browser_act", "browser_screenshot"];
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

/// A file that was not written.
#[derive(PartialEq, Eq)]
struct Unwritten {
    /// It was tried.
    has_failed: bool,
    /// Its whole path, empty when the call named none.
    at: PathBuf,
}

/// The page that was looked at last. Without a stamp or a build no look at it counts.
#[derive(Default)]
struct Preview {
    path: String,
    /// The state of its folder.
    stamp: String,
    build: String,
}

/// One request's work.
pub struct Record {
    pub edits: Edits,
    pub work: Work,
    /// The engine said that the request came to its end.
    pub is_complete: bool,
    /// How often the user's words changed.
    pub generation: u64,
    /// How many checks there were.
    pub sequence: u64,
    /// Nobody knows what the last action did.
    pub is_pending: bool,
    /// What tells the files of the previewed page from others. Empty when they are not to be hosted.
    pub preview_content: String,
    /// When the request began, if others change files too.
    began: Option<i64>,
    outputs: HashSet<PathBuf>,
    parts: Option<Parts>,
    preview: Preview,
    /// Of a page that was looked at: it may be built from other files, and it has more than its look.
    has_sources: bool,
    has_more: bool,
    has_written: bool,
    /// Something of the work was changed or checked.
    is_active: bool,
    /// The state of the workspace after the last change or check.
    revision: String,
    effects: usize,
    builds: Vec<String>,
    old_builds: Vec<String>,
    unwritten: Vec<Unwritten>,
    /// More was refused or failed than is kept here.
    is_unresolved: bool,
    has_dropped_checks: bool,
    checks: Vec<Check>,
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

/// Keeps the newest of the names in `list`, each once.
fn newest(list: &mut Vec<String>, more: impl IntoIterator<Item = String>) {
    for name in more {
        if !list.contains(&name) {
            list.push(name);
        }
    }
    let over = list.len().saturating_sub(checks::MOST);
    list.drain(..over);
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
            is_complete: false,
            generation: 0,
            sequence: 0,
            is_pending: false,
            preview_content: String::new(),
            began,
            outputs: HashSet::new(),
            parts: None,
            preview: Preview::default(),
            has_sources: false,
            has_more: false,
            has_written: false,
            is_active: false,
            revision: String::new(),
            effects: 0,
            builds: Vec::new(),
            old_builds: Vec::new(),
            unwritten: Vec::new(),
            is_unresolved: false,
            has_dropped_checks: false,
            checks: Vec::new(),
        }
    }

    fn root(&self) -> &Path {
        &self.edits.root
    }

    pub fn has_checks(&self) -> bool {
        !self.checks.is_empty()
    }

    /// The user added words, so what they allow is asked again. What they ruled out holds until then.
    pub fn words_added(&mut self) {
        self.is_complete = false;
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

    /// Holds a call to the user's words, has it done and notes what came of it. With the number of the
    /// check when it was one, for [`Self::delivered`].
    pub fn call(
        &mut self,
        call: Call<'_>,
        ask: Ask<'_>,
        run: Run<'_>,
    ) -> Result<(Done, Option<u64>), No> {
        let name = &*call.tool.name;
        if name == "remember" {
            let label = self.scope(ask)?;
            let (request, args) = (call.request, call.args);
            let refused = instruction::refuses(&self.work, Some(&label), request, args, DROPS);
            return match refused {
                Some(why) => Err(No::refused(why, "")),
                None => Ok((run(args)?, None)),
            };
        }
        let is_writer = WRITERS.contains(&name);
        let has_effect = call.tool.side_effect && !TRANSIENT.contains(&name);
        if !is_writer && !has_effect && !CHECKS.contains(&name) {
            return Ok((run(call.args)?, None));
        }
        let done = self.tried(call, has_effect, ask, run);
        if let Err(no) = &done
            && is_writer
            && no.is_an_answer()
        {
            self.not_written(&destination(name, call.args), false);
        }
        done
    }

    fn tried(
        &mut self,
        call: Call<'_>,
        has_effect: bool,
        ask: Ask<'_>,
        run: Run<'_>,
    ) -> Result<(Done, Option<u64>), No> {
        let name = &*call.tool.name;
        let mut args = call.args.clone();
        if WRITERS.contains(&name) {
            self.allow(name, &args, ask)?;
        }
        let in_parts = args.contains_key("part") || args.contains_key("more");
        if in_parts && matches!(name, "artifact_create" | "artifact_update") {
            let Some(text) = self.assembled(name, &args)? else {
                let part = &args["part"];
                let text = format!("Buffered part {part} for this request. Nothing saved yet.");
                return Ok((Done::of(text), None));
            };
            args.insert("content".into(), text.into());
        }
        let call = Call {
            args: &args,
            ..call
        };
        if has_effect {
            if self.is_pending || self.effects >= MOST_EFFECTS {
                return Err(refused("unsure"));
            }
            self.is_pending = true;
        }
        let done = self.performed(call, run);
        // What a fault left behind, nobody knows either.
        if has_effect && !matches!(&done, Err(no) if matches!(no.why, Why::Uncertain | Why::Broken))
        {
            self.is_pending = false;
        }
        let is_check = CHECKS.contains(&name);
        let done = done.inspect_err(|no| {
            if is_check && no.is_an_answer() {
                let is_blocked = no.why == Why::Refused || no.category == "blocked";
                let state = if is_blocked {
                    State::Blocked
                } else {
                    State::Failed
                };
                self.checked(name, &args, None, state);
            }
        })?;
        self.effects += usize::from(has_effect);
        if !is_check {
            return Ok((done, None));
        }
        let state = if done.is_ok {
            State::Unverified
        } else {
            State::Failed
        };
        let number = self.checked(name, &args, Some(&done), state);
        Ok((done, Some(number)))
    }

    /// Holds an edit to the user's words.
    fn allow(&mut self, name: &str, args: &Args, ask: Ask<'_>) -> Result<(), No> {
        let label = self.scope(ask)?;
        self.work.reviews = !self.edits.reviews.is_empty();
        let allowed = self.work.allow(&label, name, args);
        let extra = REFUSED.at("artifact").words();
        allowed.map(|_| ()).map_err(|allow::No { text, reason }| {
            let why = if text == extra {
                Why::Extra
            } else {
                Why::Refused
            };
            No::new(why, text, reason)
        })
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

    fn performed(&mut self, call: Call<'_>, run: Run<'_>) -> Result<Done, No> {
        let Call {
            tool,
            args,
            request,
        } = call;
        let name = &*tool.name;
        if WRITERS.contains(&name) {
            let done = if name.starts_with("artifact_") {
                Done::of(self.edits.write(name, args, request)?)
            } else {
                self.edits.check_document(args, request)?;
                run(args)?
            };
            if args.contains_key("part") {
                self.parts = None;
            }
            let destination = destination(name, args);
            if done.is_ok {
                self.written(&destination);
            } else {
                self.not_written(&destination, true);
            }
            self.changed(&destination);
            return Ok(done);
        }
        if name == PREVIEWS {
            return self.opened(args, run);
        }
        let is_private = args.get("private_preview") == Some(&Value::Bool(true));
        if (name == ACTS || (name == SHOWS && is_private)) && !self.is_current() {
            self.invalidate();
            let text = "The workspace changed. Reopen the current build.";
            return Err(No::refused(text, ""));
        }
        run(args)
    }

    // --- files ----------------------------------------------------------------------------------

    fn not_written(&mut self, path: &str, has_failed: bool) {
        let at = if path.is_empty() {
            PathBuf::new()
        } else {
            self.root().join(path)
        };
        let target = Unwritten { has_failed, at };
        if self.unwritten.len() >= MOST_EFFECTS {
            self.is_unresolved = true;
        } else if !self.unwritten.contains(&target) {
            self.unwritten.push(target);
        }
    }

    fn written(&mut self, path: &str) {
        let at = self.root().join(path);
        self.unwritten.retain(|unwritten| unwritten.at != at);
        self.outputs.insert(at);
        self.has_written = true;
    }

    /// Notes what became of a download that the server made in the place of a tool here.
    pub fn fetched(&mut self, path: &str, how: &str) {
        match how {
            "saved" => {
                self.written(path);
                self.changed(path);
            }
            "unsure" => self.is_pending = true,
            _ => self.not_written(path, false),
        }
    }

    /// Lets no check of the preview stand that a change of this file may have outdated.
    fn changed(&mut self, path: &str) {
        if !self.is_unrelated(path) {
            self.invalidate();
        }
        self.revision = self.stamp();
        self.is_active = true;
    }

    fn is_unrelated(&self, path: &str) -> bool {
        if !self.is_current() {
            return false;
        }
        let (root, page) = (self.root(), self.root().join(&self.preview.path));
        let output = if page.is_file() {
            page.parent().unwrap_or(root)
        } else {
            &page
        };
        let target = root.join(path);
        !target.starts_with(output) && target.parent() != Some(root)
    }

    /// The state of the whole workspace, empty when not all of it could be looked at.
    fn stamp(&self) -> String {
        tree::stamp(self.root()).unwrap_or_default()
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
        !self.preview.stamp.is_empty() && self.preview.stamp == self.preview_stamp()
    }

    /// What tells the page's files from others. Notes what a look at it leaves open.
    fn content(&mut self) -> String {
        let folder = self.preview_folder().to_owned();
        self.has_sources |= release::has_sources(self.root(), &folder);
        let root = Inside::root(self.root()).ok();
        let files = root.and_then(|root| release::collect(&root, &folder, &|| false).ok());
        self.has_more |= !files.as_ref().is_some_and(release::only_shows);
        files
            .map(|files| release::fingerprint(&files))
            .unwrap_or_default()
    }

    fn opened(&mut self, args: &Args, run: Run<'_>) -> Result<Done, No> {
        self.preview = Preview {
            path: word(args, "path").into(),
            ..Preview::default()
        };
        self.preview_content = self.content();
        let stamp = self.preview_stamp();
        if !self.revision.is_empty() && self.stamp() != self.revision {
            self.invalidate();
        }
        let page = run(args)?;
        let Some(seen) = &page.observed else {
            return Ok(page);
        };
        if seen.has_errors {
            self.preview_content.clear();
            self.has_more = true;
        }
        if self.old_builds.contains(&seen.build) {
            let text = "This is the old build. Rebuild and retest before finishing.";
            return Err(No::refused(text, ""));
        }
        if page.is_ok && !stamp.is_empty() && stamp == self.preview_stamp() {
            self.preview.stamp = stamp;
            self.preview.build.clone_from(&seen.build);
            newest(&mut self.builds, [seen.build.clone()]);
        }
        Ok(page)
    }

    fn invalidate(&mut self) {
        let builds = std::mem::take(&mut self.builds);
        newest(&mut self.old_builds, builds);
        self.preview.stamp.clear();
        self.preview.build.clear();
        for check in &mut self.checks {
            if check.state == State::Verified {
                check.state = State::Unverified;
            }
        }
    }

    /// Whether the page in `folder` may be hosted: it is what was looked at last, and its checks passed.
    pub fn is_ready(&self, folder: &str) -> bool {
        let page = self.root().join(&self.preview.path);
        let folder = self.root().join(folder);
        let is_seen = |check: &Check| check.is_of(PREVIEWS) && check.build == self.preview.build;
        let is_bad = |check: &Check| matches!(check.state, State::Failed | State::Blocked);
        (page == folder || page == folder.join(release::PAGE))
            && !self.preview.build.is_empty()
            && self.is_current()
            && self
                .checks
                .iter()
                .any(|check| is_seen(check) && check.state == State::Verified)
            && !self.checks.iter().any(is_bad)
            && self.unwritten.is_empty()
            && !self.is_unresolved
            && self.parts.is_none()
    }

    // --- what the user is told ------------------------------------------------------------------

    /// Lets no check of the preview stand that a later change of the workspace has outdated.
    pub fn finish(&mut self) {
        let has_worked = self.is_active
            || self.is_pending
            || !self.edits.reviews.is_empty()
            || !self.unwritten.is_empty();
        if has_worked
            && !self.is_current()
            && (self.revision.is_empty() || self.stamp() != self.revision)
        {
            self.invalidate();
        }
    }

    /// What the user is told of the work, above the reply.
    pub fn notes(&self) -> Vec<String> {
        let known = |name: &str| KNOWN.at(name).words().to_owned();
        let mut notes = Vec::new();
        if self.parts.is_some() {
            notes.push("An artifact was incomplete and was not saved.".into());
        }
        if self.is_pending {
            notes.push(known("uncertain"));
        }
        if self.has_dropped_checks {
            notes.push(known("checks_unresolved"));
        }
        if self.unwritten.iter().any(|unwritten| unwritten.has_failed) {
            notes.push(known("edit_failed"));
        }
        if self.unwritten.iter().any(|unwritten| !unwritten.has_failed) {
            notes.push(TEXTS.at("receipt").at("edit_refused").words().into());
        }
        if !self.edits.reviews.is_empty() {
            notes.push(known("review_pending"));
        }
        if self.has_checks() {
            self.page_notes(&mut notes);
        } else if self.has_written {
            notes.push(known("changes_saved"));
        }
        notes
    }

    fn page_notes(&self, notes: &mut Vec<String>) {
        let expected = |is: &dyn Fn(&Check) -> bool| {
            let found = self.checks.iter().filter(|check| is(check));
            let found: BTreeSet<_> = found.map(|check| &*check.expected).collect();
            found.into_iter().collect::<Vec<_>>().join(", ")
        };
        let failed = expected(&|check| check.state == State::Failed);
        let blocked = expected(&|check| check.state == State::Blocked);
        for (what, checks) in [("Failed", failed), ("Blocked", blocked)] {
            if !checks.is_empty() {
                notes.push(format!("{what} checks: {checks}."));
            }
        }
        let known = |name: &str| KNOWN.at(name).words().to_owned();
        let mut looked = self.checks.iter().filter(|check| !check.is_of(SHOWS));
        if self.has_sources && self.checks.iter().any(|check| check.is_of(PREVIEWS)) {
            notes.push(known("manifest_alone"));
        }
        let measured = expected(&|check| check.is_of(ACTS) && check.state == State::Verified);
        if !measured.is_empty() {
            let others = known("other_unverified");
            notes.push(format!("Measured in the preview: {measured}. {others}"));
        } else if self.has_more
            || looked.clone().next().is_none()
            || looked.any(|check| check.state != State::Verified)
        {
            notes.push(known("rendered_unverified"));
        }
        if self.checks.iter().any(|check| check.is_of(SHOWS)) {
            notes.push(known("capture_only"));
        }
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
