use std::{fs, path::Path, sync::LazyLock};

use anyhow::{Context as _, Result};
use jarvis_agent::observed::Observed;
use jarvis_engine::inert;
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

    /// Has a tool called that brings `done`, of which the model reads `read` or all.
    fn reads(
        &mut self,
        tool: &str,
        given: Value,
        done: Result<Done, No>,
        read: Option<&str>,
    ) -> Result<Done, No> {
        let tool = super::tests::tool(tool);
        let (given, mut ask) = (args(given), self.scoped());
        let call = Call {
            tool,
            args: &given,
            request: &self.request,
        };
        let (done, check) = self.record.call(call, &mut ask, &mut |_| done.clone())?;
        if let Some(number) = check {
            let whole = inert(&done.text);
            self.record.delivered(number, &done, read.unwrap_or(&whole));
        }
        Ok(done)
    }

    fn call(&mut self, tool: &str, given: Value, done: Done) -> Result<Done, No> {
        self.reads(tool, given, Ok(done), None)
    }

    fn edit(&mut self, tool: &str, given: Value) -> Result<String, No> {
        self.call(tool, given, Done::default())
            .map(|done| done.text)
    }

    pub fn preview(&mut self, path: &str, build: &str) -> Result<Done, No> {
        self.call(PREVIEWS, json!({"path": path}), seen(page(build), true))
    }

    fn said(&mut self) -> String {
        self.record.finish();
        self.record.notes().join(" ")
    }

    fn states(&self) -> Vec<State> {
        self.record.checks.iter().map(|check| check.state).collect()
    }
}

fn known(name: &str) -> &'static str {
    KNOWN.at(name).words()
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

fn tried(expect: &str, observed: Observed) -> Observed {
    Observed {
        check: expect.into(),
        ..observed
    }
}

#[test]
fn a_changed_workspace_retires_the_build_and_keeps_the_failure() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    turn.preview("", "a").unwrap();
    let failed = seen(tried("down", page("a")), false);
    turn.call(ACTS, json!({"action": "wheel", "expect": "down"}), failed)
        .unwrap();
    assert_eq!(turn.states(), [State::Verified, State::Failed]);
    turn.put("source", "edit from another chat")?;
    turn.record.finish();
    assert_eq!(turn.states(), [State::Unverified, State::Failed]);
    assert!(why(turn.preview("", "a")).contains("old build"));
    assert!(turn.said().contains("Failed checks: down"));
    Ok(())
}

#[test]
fn a_missing_or_cut_result_never_certifies_a_check() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    turn.preview("", "a").unwrap();
    let fits = seen(tried("fits", page("a")), true);
    let cut = Done {
        is_truncated: true,
        ..fits.clone()
    };
    let given = json!({"action": "observe", "expect": "fits"});
    let last = |turn: &Turn| turn.states().pop();
    turn.reads(ACTS, given.clone(), Ok(fits.clone()), Some("It fits"))
        .unwrap();
    assert_eq!(last(&turn), Some(State::Unverified));
    turn.call(ACTS, given.clone(), cut).unwrap();
    assert_eq!(last(&turn), Some(State::Unverified));
    let marked = "<data origin=\"web\">It fits the screen.</data>\nMore.";
    turn.reads(ACTS, given, Ok(fits), Some(marked)).unwrap();
    assert_eq!(last(&turn), Some(State::Verified));
    turn.call(SHOWS, json!({}), Done::of("image")).unwrap();
    assert_eq!(last(&turn), Some(State::Unverified));
    assert!(turn.said().contains(known("capture_only")));
    Ok(())
}

#[test]
fn a_desktop_or_other_page_pass_never_resolves_a_mobile_failure() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    turn.preview("site", "a").unwrap();
    let mut wheel = |port: u16, width: u64, path: &str, is_ok: bool| {
        let observed = Observed {
            viewport: (width, 844),
            initial: "top".into(),
            ..tried("down", page("a"))
        };
        let page = format!("http://127.0.0.1:{port}/{path}");
        let given = json!({"action": "wheel", "dy": 400, "expect": "down", "page": page});
        turn.call(ACTS, given, seen(observed, is_ok)).unwrap();
        turn.said()
    };
    wheel(1, 390, "home", false);
    wheel(1, 1440, "home", true);
    assert!(wheel(1, 390, "about", true).contains("Failed checks: down"));
    assert!(!wheel(2, 390, "home", true).contains("Failed checks"));
    Ok(())
}

#[test]
fn another_build_or_input_cannot_clear_a_failure() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    for (build, text, is_ok) in [
        ("a", "first", false),
        ("b", "first", true),
        ("a", "other", true),
    ] {
        turn.preview("dist", build).unwrap();
        let given = json!({"element": "e2", "expect": "fits", "text": text});
        turn.call(ACTS, given, seen(tried("fits", page(build)), is_ok))
            .unwrap();
        assert!(turn.states().contains(&State::Failed));
    }
    Ok(())
}

#[test]
fn a_start_that_is_not_known_cannot_clear_a_failure() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    turn.preview("", "a").unwrap();
    for is_ok in [false, true] {
        let given = json!({"action": "observe", "expect": "fits"});
        turn.call(ACTS, given, seen(tried("fits", page("a")), is_ok))
            .unwrap();
    }
    assert!(turn.states().contains(&State::Failed));
    Ok(())
}

#[test]
fn more_failures_than_are_kept_stay_unresolved() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    turn.preview("", "a").unwrap();
    for is_ok in [false, true] {
        for number in 0..=checks::MOST {
            let observed = Observed {
                initial: "top".into(),
                ..tried("fits", page("a"))
            };
            let given = json!({"element": format!("e{number}"), "expect": "fits"});
            turn.call(ACTS, given, seen(observed, is_ok)).unwrap();
        }
    }
    assert!(turn.record.checks.len() <= checks::MOST);
    assert!(turn.said().contains(known("checks_unresolved")));
    assert!(!turn.record.is_ready(""));
    Ok(())
}

#[test]
fn an_action_nobody_confirmed_holds_what_would_follow() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    let form = json!({"title": "Intake", "output": "form.docx", "fields": []});
    let lost = Err(No::new(Why::Uncertain, "lost", ""));
    assert_eq!(
        why(turn.reads("create_document", form.clone(), lost, None)),
        "lost"
    );
    assert!(turn.said().contains(known("uncertain")));
    let shot = turn.call(SHOWS, json!({"private_preview": true}), Done::of("no page"));
    assert!(shot.is_err());
    assert!(turn.record.is_pending);
    let next = turn.edit("artifact_create", note(json!({"content": "two"})));
    assert_eq!(why(next), REFUSED.at("unsure").words());
    assert_eq!(turn.holds(NOTE), None);
    Ok(())
}

/// Nothing was refused and nothing failed on the page: the user added words meanwhile, or nobody knows.
#[test]
fn what_ended_without_an_answer_is_no_refusal_and_no_failed_check() -> Result<()> {
    for how in [Why::Stopped, Why::Uncertain, Why::Broken] {
        let mut turn = Turn::new(&[])?;
        let form = json!({"title": "Intake", "output": "form.docx", "fields": []});
        let ended = |how| Err(No::new(how, "ended", ""));
        assert!(
            turn.reads("create_document", form, ended(how), None)
                .is_err()
        );
        let refused = TEXTS.at("receipt").at("edit_refused").words();
        assert!(!turn.said().contains(refused), "{how:?}");

        let mut turn = Turn::new(&[("dist/index.html", "<p>Tides</p>")])?;
        turn.preview("dist", "a").unwrap();
        let wheel = json!({"action": "wheel", "dy": 400, "expect": "down"});
        assert!(turn.reads(ACTS, wheel, ended(how), None).is_err());
        assert_eq!(turn.states(), [State::Verified], "{how:?}");
        assert!(turn.record.is_ready("dist"), "{how:?}");
    }
    Ok(())
}

/// A stopped action did nothing. What a fault of Jarvis left behind, nobody knows.
#[test]
fn a_fault_holds_what_would_follow_and_a_stop_does_not() -> Result<()> {
    for (how, may) in [(Why::Stopped, true), (Why::Broken, false)] {
        let mut turn = Turn::new(&[])?;
        let form = json!({"title": "Intake", "output": "form.docx", "fields": []});
        let ended = Err(No::new(how, "ended", ""));
        assert!(turn.reads("create_document", form, ended, None).is_err());
        assert_eq!(turn.said().contains(known("uncertain")), !may, "{how:?}");
        let next = turn.edit("artifact_create", note(json!({"content": "two"})));
        assert_eq!(next.is_ok(), may, "{how:?}");
    }
    Ok(())
}

#[test]
fn a_file_is_changed_only_when_the_words_ask_for_a_change() -> Result<()> {
    for (label, may) in [
        ("COMMAND", false),
        ("READ", false),
        ("NONE", false),
        ("UNFINISHED", true),
    ] {
        let mut turn = Turn::new(&[])?;
        turn.label = label;
        let form = json!({"title": "Intake", "output": "form.docx", "fields": []});
        let mut has_run = false;
        let call = Call {
            tool: tool("create_document"),
            args: &args(form),
            request: &turn.request,
        };
        let mut ask = turn.scoped();
        let mut run = |_: &Args| {
            has_run = true;
            Ok(Done::of("Made."))
        };
        assert_eq!(
            turn.record.call(call, &mut ask, &mut run).is_ok(),
            may,
            "{label}"
        );
        assert_eq!(has_run, may, "{label}");
        let made = turn.edit("artifact_create", note(json!({"content": "one"})));
        assert_eq!(made.is_ok(), may, "{label}");
        assert_eq!(turn.holds(NOTE).is_some(), may, "{label}");
    }
    Ok(())
}

#[test]
fn an_artifact_that_a_site_leaves_out_does_not_spoil_the_site() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    turn.record.work.task.set("site_only", "yes");
    let made = turn.edit("artifact_create", note(json!({"content": "one"})));
    assert_eq!(why(made), REFUSED.at("artifact").words());
    assert_eq!(turn.said(), "");
    turn.record.work.task = Task::default();
    turn.record.work.task.set("no_changes", "yes");
    assert!(
        turn.edit("artifact_create", note(json!({"content": "one"})))
            .is_err()
    );
    assert_eq!(turn.said(), TEXTS.at("receipt").at("edit_refused").words());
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
    assert!(turn.said().contains("incomplete"));
    assert_eq!(
        why(send(&mut turn, 3, "</p>", false)),
        "Send part 2 for the same artifact."
    );
    let other = note(json!({"title": "Other", "content": "", "part": 2, "more": false}));
    assert!(turn.edit("artifact_create", other).is_err());
    send(&mut turn, 2, "שלום</p>", false).unwrap();
    assert_eq!(turn.holds(NOTE).as_deref(), Some("<p>שלום</p>"));
    // The one of another title was never made, and the user is told.
    assert_eq!(
        turn.said(),
        format!(
            "{} {}",
            TEXTS.at("receipt").at("edit_refused").words(),
            known("changes_saved")
        )
    );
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
    assert!(turn.said().contains(known("review_pending")));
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
    assert!(turn.record.is_ready("demo"));
    turn.put("demo/index.html", "changed")?;
    assert!(!turn.record.is_ready("demo"));
    let gone = turn.call(ACTS, looks, seen(page("a"), true));
    assert_eq!(
        why(gone),
        "The workspace changed. Reopen the current build."
    );
    Ok(())
}

#[test]
fn a_repaired_page_can_be_hosted_after_it_failed() -> Result<()> {
    let mut turn = Turn::new(&[("demo/index.html", "missing asset")])?;
    turn.call(PREVIEWS, json!({"path": "demo"}), seen(page("a"), false))
        .unwrap();
    assert!(!turn.record.is_ready("demo"));
    turn.put("demo/index.html", "repaired")?;
    turn.preview("demo", "b").unwrap();
    assert!(turn.record.is_ready("demo"));
    assert!(!turn.record.is_ready("other"));
    assert!(!turn.said().contains("Failed checks"));

    // The same of a control on it, that began from a known state.
    let mut turn = Turn::new(&[])?;
    for (build, initial, is_ok) in [("a", "before", false), ("b", "repaired", true)] {
        turn.put("demo/index.html", build)?;
        turn.preview("demo", build).unwrap();
        let observed = Observed {
            initial: initial.into(),
            viewport: (390, 844),
            ..tried("fits", page(build))
        };
        let given = json!({"action": "observe", "expect": "fits"});
        turn.call(ACTS, given, seen(observed, is_ok)).unwrap();
        assert_eq!(turn.record.is_ready("demo"), is_ok);
    }
    assert_eq!(
        turn.said(),
        format!(
            "Measured in the preview: fits. {}",
            known("other_unverified")
        )
    );
    Ok(())
}

#[test]
fn a_look_leaves_open_only_what_the_page_has() -> Result<()> {
    let quiet = "<h1>Lantern bay</h1>";
    let (alone, unseen) = ("manifest_alone", "rendered_unverified");
    for (page, files, said) in [
        ("<h1>Lantern bay</h1><p><a href='#x'>Down</a>", &[][..], ""),
        (quiet, &["demo/notes.txt", "other/package.json"], ""),
        (quiet, &["demo/package.json"], alone),
        (quiet, &["package.json"], alone),
        ("<button>Go</button>", &[], unseen),
        ("<p onclick='go()'>Go</p>", &[], unseen),
        ("<p contenteditable>Go</p>", &[], unseen),
        ("<a href=' JavaScript:go()'>Go</a>", &[], unseen),
        ("<meta http-equiv='Refresh' content='1'>", &[], unseen),
        ("<script>1</script>", &[], unseen),
        ("<map><area href='x.html'></map>", &[], unseen),
        ("<a href='more.html'>More</a>", &["demo/more.html"], unseen),
        ("<img src='gone.png'>", &[], unseen),
    ] {
        let mut turn = Turn::new(&[("demo/index.html", page)])?;
        files.iter().try_for_each(|file| turn.put(file, ""))?;
        turn.preview("demo", "b").unwrap();
        let expected = if said.is_empty() { "" } else { known(said) };
        assert_eq!(turn.said(), expected, "{page} {files:?}");
        // What changed since then is not what was looked at.
        turn.put("demo/index.html", "<h1>Else</h1>")?;
        assert!(turn.said().contains(known(unseen)), "{page}");
    }
    Ok(())
}

#[test]
fn a_build_beside_its_sources_says_what_it_cannot_prove() -> Result<()> {
    let files = [
        ("shop/dist/index.html", "<h1>Shop</h1>"),
        ("shop/page.src", "Shop"),
    ];
    let mut turn = Turn::new(&files)?;
    turn.preview("shop/dist/index.html", "b").unwrap();
    assert_eq!(turn.said(), known("manifest_alone"));
    Ok(())
}

#[test]
fn a_page_with_errors_is_never_told_as_seen_or_hosted() -> Result<()> {
    let mut turn = Turn::new(&[("demo/index.html", "<svg><image href='gone.png'/></svg>")])?;
    let observed = Observed {
        has_errors: true,
        ..page("b")
    };
    turn.call(PREVIEWS, json!({"path": "demo"}), seen(observed, true))
        .unwrap();
    assert_eq!(turn.said(), known("rendered_unverified"));
    assert_eq!(turn.record.preview_content, "");
    Ok(())
}

#[test]
fn a_corrected_file_retires_the_failure_of_that_file() -> Result<()> {
    let mut turn = Turn::new(&[("demo/index.html", "Demo")])?;
    let form = |name: &str| json!({"title": "Intake", "output": name, "fields": []});
    let failed = || Done::not("in the way", "");
    turn.call("create_document", form("demo/form.docx"), failed())
        .unwrap();
    turn.preview("demo", "a").unwrap();
    assert!(!turn.record.is_ready("demo"));
    assert!(turn.said().contains(known("edit_failed")));
    let made = Done::of("Made.");
    turn.call("create_document", form("demo/other.docx"), made.clone())
        .unwrap();
    turn.preview("demo", "b").unwrap();
    assert!(!turn.record.is_ready("demo"));
    turn.call("create_document", form("demo/form.docx"), made)
        .unwrap();
    turn.preview("demo", "c").unwrap();
    assert!(turn.record.is_ready("demo"));
    Ok(())
}

#[test]
fn a_download_of_the_server_counts_as_a_change() -> Result<()> {
    let mut turn = Turn::new(&[("demo/index.html", "Demo")])?;
    turn.preview("demo", "a").unwrap();
    turn.put("demo/map.png", "map")?;
    turn.record.fetched("demo/map.png", "saved");
    assert!(!turn.record.is_ready("demo"));
    turn.record.fetched("demo/other.png", "refused");
    assert!(
        turn.said()
            .contains(TEXTS.at("receipt").at("edit_refused").words())
    );
    turn.record.fetched("demo/other.png", "unsure");
    assert!(turn.said().contains(known("uncertain")));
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
    let refused = turn.edit("remember", given.clone());
    assert_eq!(why(refused), REFUSED.at("instruction").words());
    turn.label = "PREFERENCE";
    assert!(turn.call("remember", given, Done::of("Kept.")).is_ok());
    let other = turn.edit("remember", json!({"note": "I use miles."}));
    assert_eq!(why(other), REFUSED.at("exact").words());
    assert_eq!(turn.said(), "");
    Ok(())
}
