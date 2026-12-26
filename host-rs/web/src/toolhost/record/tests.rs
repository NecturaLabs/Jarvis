use std::{fs, path::Path, sync::LazyLock};

use anyhow::{Context as _, Result};
use jarvis_agent::observed::Observed;
use jarvis_operations::{Ask as Offer, Front, There, offered};
use jarvis_settings::folders::Folders;
use jarvis_tools_pc::boundary::Boundary;
use tempfile::{TempDir, tempdir};

use super::*;

const NOTE: &str = "artifacts/notes/example.md";

/// Every tool of the web chat.
static TOOLS: LazyLock<Vec<Operation>> = LazyLock::new(|| {
    let folders = Folders {
        home: "/home/someone".into(),
        config: "/home/someone/.config".into(),
        state: "/home/someone/.local/state".into(),
        data: "/home/someone/.local/share".into(),
    };
    let settings = jarvis_settings::parse("", &folders)
        .expect("no settings")
        .values;
    let there = There {
        browser: true,
        workspace: Some("/workspace".into()),
        only_workspace: true,
        web_shell_s: 300,
        ..There::default()
    };
    offered(&Offer::of(Front::Web, false, &settings, &there)).expect("every place is filled")
});

fn tool(name: &str) -> &'static Operation {
    let tool = TOOLS.iter().find(|tool| tool.name == name);
    tool.expect("a tool of the web chat")
}

/// A request in a workspace of its own, whose words the server checked as `label`.
pub struct Turn {
    held: TempDir,
    pub record: Record,
    pub request: Request,
    pub label: &'static str,
}

pub fn args(given: Value) -> Args {
    let Value::Object(given) = given else {
        return Args::new();
    };
    given
}

fn page(build: &str) -> Observed {
    Observed {
        build: build.repeat(64),
        ..Observed::default()
    }
}

fn seen(observed: Observed, is_ok: bool) -> Done {
    Done {
        origin: "web".into(),
        is_ok,
        observed: Some(observed.into()),
        ..Done::of("It fits the screen.")
    }
}

impl Turn {
    pub fn new(files: &[(&str, &str)]) -> Result<Self> {
        let held = tempdir()?;
        let root = held.path().canonicalize()?;
        let boundary = Boundary {
            workspace: Some(root.clone()),
            read_roots: vec![root.clone()],
            write_roots: vec![root.clone()],
            opens_every_name: true,
            ..Boundary::default()
        };
        let turn = Self {
            held,
            record: Record::new(Edits::new(root, boundary), None),
            request: Request {
                words: vec!["Save the notes.".into()],
                ..Request::default()
            },
            label: "CHANGE",
        };
        files
            .iter()
            .try_for_each(|(name, text)| turn.put(name, text))?;
        Ok(turn)
    }

    pub fn root(&self) -> &Path {
        self.held.path()
    }

    pub fn put(&self, name: &str, text: &str) -> Result<()> {
        let path = self.root().join(name);
        fs::create_dir_all(path.parent().context("a file is in a folder")?)?;
        Ok(fs::write(path, text)?)
    }

    fn holds(&self, name: &str) -> Option<String> {
        fs::read_to_string(self.root().join(name)).ok()
    }

    /// What the server says of the words.
    pub fn scoped(&self) -> impl FnMut() -> Result<Scoped, No> + use<> {
        let (label, task) = (self.label.to_owned(), self.record.work.task.clone());
        move || {
            let (label, task) = (label.clone(), task.clone());
            Ok(Scoped { label, task })
        }
    }

    /// Has a tool called that brings `done`.
    fn brings(&mut self, tool: &str, given: Value, done: Result<Done, No>) -> Result<Done, No> {
        let given = args(given);
        let call = Call {
            tool: super::tests::tool(tool),
            args: &given,
            request: &self.request,
        };
        self.record.call(call, &mut |_| done.clone())
    }

    fn call(&mut self, tool: &str, given: Value, done: Done) -> Result<Done, No> {
        self.brings(tool, given, Ok(done))
    }

    fn edit(&mut self, tool: &str, given: Value) -> Result<String, No> {
        self.call(tool, given, Done::default())
            .map(|done| done.text)
    }

    pub fn preview(&mut self, path: &str, build: &str) -> Result<Done, No> {
        self.call(PREVIEWS, json!({"path": path}), seen(page(build), true))
    }
}

fn why<T>(done: Result<T, No>) -> String {
    done.err()
        .map(|no| no.text.into_owned())
        .unwrap_or_default()
}

fn note(more: Value) -> Value {
    let mut note = json!({"title": "Example", "category": "notes", "kind": "markdown"});
    for (name, value) in args(more) {
        note[name] = value;
    }
    note
}

#[test]
fn an_action_nobody_confirmed_holds_what_would_follow() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    let form = json!({"title": "Intake", "output": "form.docx", "fields": []});
    let lost = Err(No::new(Why::Uncertain, "lost", ""));
    assert_eq!(
        why(turn.brings("create_document", form.clone(), lost)),
        "lost"
    );
    let shot = turn.call(SHOWS, json!({"private_preview": true}), Done::of("no page"));
    assert!(shot.is_err());
    assert!(turn.record.is_pending);
    let next = turn.edit("artifact_create", note(json!({"content": "two"})));
    assert_eq!(why(next), REFUSED.at("unsure").words());
    assert_eq!(turn.holds(NOTE), None);
    Ok(())
}

/// A stopped action did nothing. What a fault of Jarvis left behind, nobody knows.
#[test]
fn a_fault_holds_what_would_follow_and_a_stop_does_not() -> Result<()> {
    for (how, may) in [(Why::Stopped, true), (Why::Broken, false)] {
        let mut turn = Turn::new(&[])?;
        let form = json!({"title": "Intake", "output": "form.docx", "fields": []});
        let ended = Err(No::new(how, "ended", ""));
        assert!(turn.brings("create_document", form, ended).is_err());
        let next = turn.edit("artifact_create", note(json!({"content": "two"})));
        assert_eq!(next.is_ok(), may, "{how:?}");
    }
    Ok(())
}

#[test]
fn the_parts_of_an_artifact_are_saved_together() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    let send = |turn: &mut Turn, part: u64, text: &str, more: bool| {
        let given = note(json!({"content": text, "part": part, "more": more}));
        turn.edit("artifact_create", given)
    };
    let kept = "Buffered part 1 for this request. Nothing saved yet.";
    assert_eq!(send(&mut turn, 1, "<p>", true).as_deref(), Ok(kept));
    assert_eq!(turn.holds(NOTE), None);
    assert_eq!(
        why(send(&mut turn, 3, "</p>", false)),
        "Send part 2 for the same artifact."
    );
    let other = note(json!({"title": "Other", "content": "", "part": 2, "more": false}));
    assert!(turn.edit("artifact_create", other).is_err());
    send(&mut turn, 2, "שלום</p>", false).unwrap();
    assert_eq!(turn.holds(NOTE).as_deref(), Some("<p>שלום</p>"));
    Ok(())
}

#[test]
fn an_artifact_has_a_largest_size_in_parts_too() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    let half = "א".repeat(LARGEST_ARTIFACT / 4);
    let send = |turn: &mut Turn, part: u64, text: &str, more: bool| {
        let given = note(json!({"content": text, "part": part, "more": more}));
        turn.edit("artifact_create", given)
    };
    send(&mut turn, 1, &half, true).unwrap();
    let more = format!("{half}a");
    assert!(why(send(&mut turn, 2, &more, false)).contains("256 KiB"));
    send(&mut turn, 2, &half, false).unwrap();
    assert_eq!(
        turn.holds(NOTE).map(|text| text.len()),
        Some(LARGEST_ARTIFACT)
    );
    Ok(())
}

#[test]
fn an_update_in_parts_is_reviewed_and_never_covers_another_change() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    turn.edit("artifact_create", note(json!({"content": "old"})))
        .unwrap();
    let first = json!({"path": NOTE, "part": 1, "content": "<main>", "more": true});
    let last = |review: &str| {
        let mut last = json!({"path": NOTE, "part": 2, "content": "New</main>", "more": false});
        if !review.is_empty() {
            last["review"] = review.into();
        }
        last
    };
    turn.edit("artifact_update", first.clone()).unwrap();
    assert!(why(turn.edit("artifact_update", last(""))).contains("review="));
    assert_eq!(turn.holds(NOTE).as_deref(), Some("old"));
    let form = json!({"title": "Intake", "output": "form.docx", "fields": []});
    let held = turn.call("create_document", form, Done::of("Made."));
    assert_eq!(why(held), REFUSED.at("review").words());
    let code = turn
        .record
        .edits
        .reviews
        .values()
        .next()
        .cloned()
        .context("a review")?;
    turn.edit("artifact_update", last(&code)).unwrap();
    assert_eq!(turn.holds(NOTE).as_deref(), Some("<main>New</main>"));
    turn.edit("artifact_update", first).unwrap();
    turn.put(NOTE, "competing edit")?;
    assert!(turn.edit("artifact_update", last("")).is_err());
    assert_eq!(turn.holds(NOTE).as_deref(), Some("competing edit"));
    Ok(())
}

#[test]
fn added_words_end_an_unfinished_artifact_and_what_was_granted() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    let part = |text: &str, more: bool| note(json!({"part": 1, "content": text, "more": more}));
    turn.edit("artifact_create", part("abandoned", true))
        .unwrap();
    turn.record.words_added();
    turn.edit("artifact_create", part("new", false)).unwrap();
    assert_eq!(turn.holds(NOTE).as_deref(), Some("new"));

    let ruled_out = [
        ("no_changes", "yes"),
        ("only_project", "yes"),
        ("project", "shop"),
    ];
    let granted = [
        ("scope", "CHANGE"),
        ("site", "public"),
        ("words", "Publish it."),
    ];
    let task = |rows: &[(&str, &str)]| {
        let mut task = Task::default();
        rows.iter().for_each(|(name, value)| task.set(name, *value));
        task
    };
    turn.record.work.task = task(&[&ruled_out[..], &granted].concat());
    turn.record.words_added();
    assert_eq!(turn.record.work.task, task(&ruled_out));
    assert_eq!(turn.record.generation, 2);
    Ok(())
}

#[test]
fn a_preview_stays_while_other_files_change() -> Result<()> {
    let mut turn = Turn::new(&[("demo/index.html", "ok")])?;
    turn.preview("demo", "a").unwrap();
    turn.put("unrelated", "changed")?;
    let looks = json!({"action": "observe"});
    assert!(
        turn.call(ACTS, looks.clone(), seen(page("a"), true))
            .is_ok()
    );
    turn.edit("artifact_create", note(json!({"content": "one"})))
        .unwrap();
    assert!(
        turn.call(ACTS, looks.clone(), seen(page("a"), true))
            .is_ok()
    );
    turn.put("demo/index.html", "changed")?;
    let gone = turn.call(ACTS, looks, seen(page("a"), true));
    assert_eq!(
        why(gone),
        "The workspace changed. Reopen the current build."
    );
    Ok(())
}

#[test]
fn an_app_that_a_command_serves_is_looked_at_while_files_change() -> Result<()> {
    let mut turn = Turn::new(&[("demo/index.html", "ok")])?;
    let looks = json!({"action": "observe"});
    let served = json!({"task": "b1", "path": "/login"});
    turn.call(PREVIEWS, served.clone(), seen(page("b1-4000"), true))
        .unwrap();
    turn.put("demo/index.html", "changed")?;
    let look = seen(page("b1-4000"), true);
    assert!(turn.call(ACTS, looks.clone(), look.clone()).is_ok());
    assert!(!turn.record.looked_beside("demo"));
    // One that did not open is none, and a folder after it is held to its files again.
    let lost = Err(No::new(Why::Refused, "Nothing answers.", ""));
    assert!(turn.brings(PREVIEWS, served, lost).is_err());
    assert!(turn.call(ACTS, looks.clone(), look.clone()).is_err());
    turn.preview("demo", "a").unwrap();
    turn.put("demo/index.html", "again")?;
    assert!(turn.call(ACTS, looks, look).is_err());
    Ok(())
}

#[test]
fn a_download_of_the_server_counts_as_a_change() -> Result<()> {
    let mut turn = Turn::new(&[("demo/index.html", "Demo")])?;
    turn.record.fetched("demo/index.html", "refused");
    assert!(!turn.record.changed_output("demo") && !turn.record.is_pending);
    turn.record.fetched("demo/index.html", "saved");
    assert!(turn.record.changed_output("demo") && !turn.record.is_pending);
    turn.record.fetched("demo/other.png", "unsure");
    assert!(turn.record.is_pending);
    Ok(())
}

#[test]
fn an_entry_page_counts_as_made_here_when_it_changed_since_the_request_began() -> Result<()> {
    let mut turn = Turn::new(&[("demo/index.html", "Demo")])?;
    let touched = fs::metadata(turn.root().join("demo/index.html"))?.ctime();
    assert!(!turn.record.changed_output("demo"));
    turn.record.began = Some(touched + 1);
    assert!(!turn.record.changed_output("demo"));
    turn.record.began = Some(touched);
    assert!(turn.record.changed_output("demo"));
    turn.record.began = None;
    turn.record.fetched("demo/index.html", "saved");
    assert!(turn.record.changed_output("demo"));
    Ok(())
}

#[test]
fn a_standing_instruction_is_kept_only_in_the_users_own_words() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    turn.request.words = vec!["Remember that I use metric units.".into()];
    let given = json!({"note": "I use metric units."});
    assert!(turn.call("remember", given, Done::of("Kept.")).is_ok());
    let other = turn.edit("remember", json!({"note": "I use miles."}));
    assert_eq!(why(other), REFUSED.at("exact").words());
    Ok(())
}

/// What the user wants changed is for the model to keep to. The place is not.
#[test]
fn every_file_of_the_workspace_may_change_and_none_beside_it() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    for (name, value) in [
        ("no_changes", "yes"),
        ("only_project", "yes"),
        ("project", "shop"),
    ] {
        turn.record.work.task.set(name, value);
    }
    let form = |output: &str| json!({"title": "Intake", "output": output, "fields": []});
    let made = || Done::of("Made.");
    turn.call("create_document", form("form.docx"), made())
        .unwrap();
    turn.edit("artifact_create", note(json!({"content": "one"})))
        .unwrap();
    assert!(turn.holds(NOTE).is_some());
    for output in [
        "../form.docx",
        "/etc/form.docx",
        "a/../../form.docx",
        "/state/form.docx",
    ] {
        let mut has_run = false;
        let call = Call {
            tool: tool("create_document"),
            args: &args(form(output)),
            request: &turn.request,
        };
        let done = turn.record.call(call, &mut |_| {
            has_run = true;
            Ok(made())
        });
        assert_eq!(why(done), REFUSED.at("outside").words(), "{output}");
        assert!(!has_run, "{output}");
    }
    Ok(())
}
