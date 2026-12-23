//! Whether one edit or command keeps to the user's words.

use std::sync::LazyLock;

use jarvis_program::words::fill;
use serde::Deserialize;
use serde_json::{Value, json};

use super::{Task, UNFINISHED, refused, words};
use crate::{
    Args,
    facts::{FACTS, lists},
    path::Pure,
    shown,
};

/// The user's folder, as the engine names it.
const WORKSPACE: &str = "/workspace/";
/// The user's whole folder, as they may spell it.
pub(super) const WHOLE: [&str; 4] = [".", "./", "/workspace", "/workspace/"];
/// The folder of saved artifacts.
const ARTIFACTS: &str = "artifacts";

#[derive(Deserialize)]
struct Choices {
    /// The tools that write a file.
    web_writers: Vec<String>,
    kind_extension: std::collections::HashMap<String, Vec<String>>,
}

static CHOICES: LazyLock<Choices> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../../contracts/choices.json"))
        .expect("contracts/choices.json holds the writers")
});

/// The sentences that other parts say, too.
struct Texts {
    /// No report or page is written as a file.
    page: String,
    read_only: String,
}

static TEXTS: LazyLock<Texts> = LazyLock::new(|| {
    let texts: Value = serde_json::from_str(include_str!("../../../../contracts/texts.json"))
        .expect("contracts/texts.json is JSON");
    let text = |at: &str| {
        let text = texts.pointer(at).and_then(Value::as_str);
        text.expect("contracts/texts.json has every sentence")
            .to_owned()
    };
    Texts {
        page: text("/artifacts/page"),
        read_only: text("/receipt/known/read_only"),
    }
});

/// What a request may change, by the user's words and by what the request before it left to do.
#[derive(Clone, Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Work {
    /// The user's folder on this PC, links followed.
    pub root: String,
    pub task: Task,
    pub prior_project: String,
    pub prior_project_is_file: bool,
    /// Whether a replacement of a document still waits for an answer.
    pub reviews: bool,
}

/// Why something may not be done, and the kind of reason.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct No {
    pub text: String,
    pub reason: &'static str,
}

fn no(name: &str, reason: &'static str) -> No {
    let text = refused(name).into();
    No { text, reason }
}

impl Work {
    fn continued(&self) -> &str {
        let goes_on = !self.task.get("constraints").is_empty();
        if goes_on { &self.prior_project } else { "" }
    }

    /// The folder or file the user named, below their folder; empty when they named none. It stays
    /// theirs when it disappears or becomes something else.
    pub fn project(&self) -> String {
        let named = self
            .task
            .get("project")
            .trim_matches(super::check::is_space);
        let named = named
            .strip_prefix("./")
            .unwrap_or(named)
            .trim_end_matches('/');
        let continued = self.continued();
        let project = if continued.is_empty() {
            named
        } else {
            continued
        };
        let root = Pure::new(&self.root);
        let base = root.join(project);
        if project.is_empty() || !base.is_inside(&root) || base == root {
            return String::new();
        }
        let current = self.texts().join("\n");
        let referenced = self.task.0.get("referenced_project");
        if continued.is_empty()
            && !current.contains(project)
            && referenced.is_none_or(|referenced| referenced != project)
        {
            return String::new();
        }
        base.below(&root).unwrap_or_default()
    }

    /// Notes once whether what the user named is a file, before anything can change that.
    pub fn bind_target(&mut self, is_file: impl Fn(&str) -> bool) {
        let project = self.project();
        self.task.0.remove("named_file");
        if project.is_empty()
            || !self.task.get("referenced_project").is_empty()
            || !self.continued().is_empty()
        {
            return;
        }
        if is_file(&project) {
            self.task.set("named_file", project);
        }
    }

    pub fn is_named_file(&self, project: &str) -> bool {
        if project.is_empty() {
            return false;
        }
        if self.continued().is_empty() {
            return self
                .task
                .0
                .get("named_file")
                .is_some_and(|file| file == project);
        }
        project == self.prior_project && self.prior_project_is_file
    }

    fn texts(&self) -> [&str; 2] {
        ["words", "constraints"].map(|key| self.task.get(key))
    }

    /// Whether the user set a limit that names no folder, as with "change only notes.md". What they named is
    /// then all that may change. Their whole folder is no limit.
    fn is_limited_to_names(&self) -> bool {
        let names_all = |spelled: &str| words::names_all(spelled, &self.texts());
        self.task.is("only_project")
            && self.project().is_empty()
            && !WHOLE.into_iter().any(names_all)
    }

    /// Whether a file is one that the request is about: in the folder the user named, or named by them.
    pub fn in_project(&self, value: &str) -> bool {
        let root = Pure::new(&self.root);
        let target = root.join(value);
        if !target.is_inside(&root) {
            return false;
        }
        let project = self.project();
        let is_by_name = self.is_limited_to_names();
        if !is_by_name && target.below(&root.join(&project)).is_some() {
            return true;
        }
        if !is_by_name && self.task.is("only_project") {
            return false; // "only shop, not config.json" names a file to keep it out
        }
        let texts = self.texts();
        let below = &target.parts[root.parts.len()..];
        if below.is_empty() {
            return words::names_file(".", &texts);
        }
        (1..=below.len()).any(|parts| words::names_file(&below[..parts].join("/"), &texts))
    }

    /// Holds an edit or a command to the user's words, whose check gave `scope`. Gives what a command is
    /// limited to besides.
    pub fn allow(&self, scope: &str, name: &str, args: &Args) -> Result<Limits, No> {
        if name == "run_command" {
            return self.command(scope, args);
        }
        let facts = &FACTS.web;
        let is_document = lists(&facts.documents, name);
        let destination = if is_document { "output" } else { "path" };
        let given = args.get(destination).map(shown::text);
        let root = Pure::new(&self.root);
        let target = root.join(given.as_deref().unwrap_or_default());
        let changes = lists(&facts.changes, scope);
        let may_write = !self.task.is("no_changes")
            && changes
            && (scope != "SHELL" || name == "workspace_download");
        let artifacts = root.join(ARTIFACTS);
        let is_artifact = name.starts_with("artifact_") || target.below(&artifacts).is_some();
        if name == "write_file" && is_artifact && is_page(target.name()) {
            let text = TEXTS.page.clone();
            return Err(No {
                text,
                reason: "target",
            });
        }
        if may_write && target.is_inside(&root) && is_artifact && self.task.is("site_only") {
            return Err(no("artifact", "scope"));
        }
        if given
            .as_deref()
            .is_some_and(|given| !self.in_project(given))
        {
            return Err(no("elsewhere", "target"));
        }
        if is_document && self.reviews {
            return Err(no("review", "denied"));
        }
        if may_write && lists(&CHOICES.web_writers, name) {
            return Ok(Limits::of(args));
        }
        Err(no("scope", "scope"))
    }

    fn command(&self, scope: &str, args: &Args) -> Result<Limits, No> {
        if self.task.is("no_commands") {
            return Err(no("commands", "scope"));
        }
        let mut limits = Limits::of(args);
        if !lists(&FACTS.web.changes, scope) || self.task.is("no_changes") {
            limits.read_only = true;
        }
        // A build, a package manager and Git also write outside the folder they run in, so naming a
        // project does not confine them. Asking for it does.
        let project = self.project();
        if self.is_limited_to_names() {
            limits.read_only = true; // the file tools can still change what the user named
        }
        if !self.task.is("only_project") || project.is_empty() {
            return Ok(limits);
        }
        if !self.is_named_file(&project) {
            limits.folder = Some(project);
        } else if let Some((folder, _)) = project.rsplit_once('/') {
            limits.folder = Some(folder.into());
        } else {
            limits.read_only = true; // the file tools can still change that one file
        }
        Ok(limits)
    }

    /// The answer to the engine about an edit or a command.
    pub fn answer(&self, scope: &str, name: &str, args: &Args) -> Value {
        let mut args = args.clone();
        if let Some(Value::String(path)) = args.get_mut("path") {
            let short = path.trim_matches(super::check::is_space);
            *path = short.strip_prefix(WORKSPACE).unwrap_or(short).into();
        }
        match self.allow(scope, name, &args) {
            Err(No { text, reason }) => json!({"ok": false, "text": text, "reason": reason}),
            Ok(Limits {
                read_only: true, ..
            }) => {
                json!({"ok": true, "read_only": true, "text": TEXTS.read_only})
            }
            Ok(Limits {
                folder: Some(folder),
                ..
            }) => {
                let text = fill(&FACTS.web.one_folder, &[("folder", &folder)]);
                json!({"ok": true, "folder": folder, "text": text})
            }
            Ok(_) => json!({"ok": true}),
        }
    }

    /// Whether the words let something change or a command run, by what the check gave.
    pub fn lets_change(&self) -> bool {
        let scope = self.task.get("scope");
        scope == "COMMAND" || FACTS.web.changes.iter().any(|change| change == scope)
    }

    /// Whether the check could tell what the words allow.
    pub fn is_unfinished(&self) -> bool {
        self.task.get("scope") == UNFINISHED
    }
}

/// What a command that may run is limited to.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Limits {
    pub read_only: bool,
    /// The only folder it may write to.
    pub folder: Option<String>,
}

impl Limits {
    /// What the call itself asks to be limited to.
    fn of(args: &Args) -> Self {
        let given = |key: &str| args.get(key).filter(|value| is_something(value));
        Self {
            read_only: given("read_only").is_some(),
            folder: given("project").map(shown::text),
        }
    }
}

/// Whether Python takes a value for yes.
pub fn is_something(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(yes) => *yes,
        Value::Number(number) => number.as_f64() != Some(0.0),
        Value::String(words) => !words.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(items) => !items.is_empty(),
    }
}

/// Whether a file is a web page by its name.
fn is_page(name: &str) -> bool {
    let name = name.to_lowercase();
    let extension = name.rsplit_once('.').map(|(_, extension)| extension);
    extension.is_some_and(|extension| lists(&CHOICES.kind_extension["html"], extension))
}
