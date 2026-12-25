use super::*;
use crate::Settings;

#[derive(Default)]
struct Events(Vec<Value>);
impl Interaction for Events {
    fn emit(&mut self, event: Value) {
        self.0.push(event);
    }
    fn approve(&mut self, _: Value) -> String {
        panic!("a plan cannot request permission")
    }
}

fn denying(tool: &str) -> Settings {
    Settings {
        denied: [tool.to_owned()].into(),
        ..Settings::default()
    }
}

/// What an editor's request is offered without project access, less one denied tool.
fn offered(denied: &str) -> Vec<Value> {
    tools::schemas(
        &Given::default(),
        &denying(denied),
        "read_only",
        false,
        &Abilities::default(),
        &|_| false,
        &[],
    )
}

fn replace(turn: &mut Turn, ui: &mut Events, rows: Value) -> Value {
    let mut args = json!({"todos":rows});
    if !validate(&offered(""), "todo_write", &mut args) {
        return denial("invalid_arguments");
    }
    turn.plan(&args, ui).unwrap()
}

#[test]
fn explicit_answer_is_contained_and_only_final_when_alone() {
    let schemas = offered("");
    let mut args = json!({"reply":" 42 "});
    assert!(validate(&schemas, "no_action", &mut args));
    assert_eq!(explicit_answer(&args, 1), Some("42"));
    assert_eq!(explicit_answer(&args, 2), None);
    assert_eq!(explicit_answer(&json!({"reply":"  "}), 1), None);
    assert_eq!(tools::lookup("no_action").unwrap()["effect"], false);
    for mut bad in [
        json!({"reply":"a".repeat(4001)}),
        json!({"reply":"yes","repeat":3}),
        json!({"reply":3}),
    ] {
        assert!(!validate(&schemas, "no_action", &mut bad));
    }
    assert!(validate(
        &schemas,
        "no_action",
        &mut json!({"reply":"🎵".repeat(4000)})
    ));
}

#[test]
fn plan_replaces_normalized_tasks_and_clears_without_granting_access() {
    let mut turn = Turn {
        denied: true,
        ..Default::default()
    };
    let mut ui = Events::default();
    let rows = json!([{"content":"  Inspect\n\tfile\u{202e} sample ","status":" in_progress "},{"content":"List","status":" completed "}]);
    assert_eq!(
        replace(&mut turn, &mut ui, json!(rows.to_string()))["text"],
        "1/2 complete"
    );
    assert_eq!(
        ui.0[0]["entries"],
        json!([{"content":"Inspect file sample","status":"in_progress"},{"content":"List","status":"completed"}])
    );
    assert_eq!(turn.pending, 1);
    assert_eq!(
        replace(
            &mut turn,
            &mut ui,
            json!([{"content":"Read","status":" completed "}])
        )["text"],
        "1/1 complete"
    );
    assert_eq!(turn.pending, 0);
    assert_eq!(
        replace(&mut turn, &mut ui, json!([]))["text"],
        "Plan cleared"
    );
    assert_eq!(ui.0[2], json!({"type":"plan","entries":[]}));
    assert!(turn.denied && turn.loaded.is_empty() && turn.actions.is_empty());
    let disabled = offered("todo_write");
    assert!(!validate(&disabled, "todo_write", &mut json!({"todos":[]})));
    for schema in offered("") {
        assert!(!matches!(
            schema["function"]["name"].as_str(),
            Some("run_command" | "read_file" | "write_file" | "list_files" | "search_files")
        ));
    }
}

#[test]
fn invalid_plan_preserves_previous_tasks() {
    let mut turn = Turn::default();
    let mut ui = Events::default();
    let row = json!({"content":"a".repeat(200),"status":"pending"});
    assert_eq!(
        replace(&mut turn, &mut ui, json!(vec![row.clone(); 20]))["text"],
        "0/20 complete"
    );
    for rows in [
        json!([{"content":"missing status"}]),
        json!([{"status":"pending"}]),
        json!([{"content":"a".repeat(201),"status":"pending"}]),
        json!([{"content":"\u{200b}","status":"pending"}]),
        json!([{"content":"A","status":"unknown"}]),
        json!([{"content":"A","status":"in_progress"},{"content":"B","status":"in_progress"}]),
        json!(vec![row; 21]),
        json!("[bad"),
        json!([false]),
    ] {
        assert_eq!(
            replace(&mut turn, &mut ui, rows.clone())["ok"],
            false,
            "{rows}"
        );
        assert_eq!(turn.pending, 20);
        assert_eq!(ui.0.len(), 1);
    }
}

#[test]
fn unfinished_work_reminds_once_for_plain_and_explicit_answers() {
    for id in [Some("reply-id"), None] {
        let mut turn = Turn::default();
        let mut messages = vec![];
        replace(
            &mut turn,
            &mut Events::default(),
            json!([{"content":"Inspect","status":"pending"},{"content":"Read","status":"in_progress"}]),
        );
        assert!(turn.carry_on("Which file?", id, false, &mut messages));
        assert_eq!(messages.len(), 2);
        if let Some(uid) = id {
            assert_eq!(messages[0]["role"], "tool");
            assert_eq!(messages[0]["tool_call_id"], uid);
        } else {
            assert_eq!(
                messages[0],
                json!({"role":"assistant","content":"Which file?"})
            );
        }
        assert!(
            messages[1]["content"]
                .as_str()
                .unwrap()
                .contains("Open tasks remaining: 2")
        );
        assert!(!turn.carry_on("Which file?", id, false, &mut messages));
        turn.reminded = false;
        assert!(!turn.carry_on("Blocked", id, true, &mut messages));
        assert_eq!(messages.len(), 2);
    }
}

#[test]
fn answer_can_repeat_after_reminder_without_using_tool_budget() {
    let mut turn = Turn::default();
    let args = json!({"reply":"Which file?"});
    assert!(turn.new_call("no_action", &args));
    assert!(turn.new_call("no_action", &args));
    assert!(turn.seen.is_empty());
    assert!(!Turn::counts_call("no_action", false));
    assert!(Turn::counts_call("todo_write", false));
}

#[test]
fn only_new_successful_work_replenishes_five_reminders() {
    let mut turn = Turn::default();
    replace(
        &mut turn,
        &mut Events::default(),
        json!([{"content":"Inspect","status":"pending"}]),
    );
    let mut messages = vec![];
    for _ in 0..5 {
        assert!(turn.carry_on("Working", None, false, &mut messages));
        turn.note_progress("todo_write", true, true);
    }
    for (name, ok, fresh) in [
        ("no_action", true, true),
        ("read_file", true, false),
        ("read_file", false, true),
    ] {
        turn.note_progress(name, ok, fresh);
        assert!(!turn.carry_on("Working", None, false, &mut messages));
    }
    turn.note_progress("read_file", true, true);
    assert!(turn.carry_on("Working", None, false, &mut messages));
}

#[test]
fn changed_code_is_sent_back_once_until_a_linter_passes() {
    let write = |path: &str| ("write_file", json!({"path":path}), json!({"ok":true}));
    let run = |command: &str, exit: i64| {
        (
            "run_command",
            json!({"command":command}),
            json!({"ok":exit == 0,"started":true,"exit_code":exit}),
        )
    };
    for (steps, asked) in [
        (vec![write("src/main.ts")], true),
        (vec![write("src/main.ts"), run("bun run build", 0)], true),
        (vec![write("src/main.ts"), run("bun run lint", 1)], true),
        (vec![run("bun run lint", 0), write("app.py")], true),
        (vec![write("src/main.ts"), run("bun run lint", 0)], false),
        (
            vec![write("app.py"), run("uvx ruff check app.py", 0)],
            false,
        ),
        (vec![write("a.ts"), run("bash .lint/check.sh", 3)], false),
        (vec![write("notes.md")], false),
        // Installing or reading a linter is not running it, and a pipe hides how it ended.
        (
            vec![write("a.ts"), run("bun add -d @biomejs/biome", 0)],
            true,
        ),
        (
            vec![
                write("a.ts"),
                run("python3 lint-standards/lint.py install typescript", 0),
            ],
            true,
        ),
        (vec![write("a.ts"), run("cat .lint/biome.jsonc", 0)], true),
        (
            vec![write("a.ts"), run("bun run lint 2>&1 | tail -20", 0)],
            true,
        ),
        (vec![write("a.ts"), run("bun run lint || true", 0)], true),
        (
            vec![write("a.ts"), run("bun install && bun run lint", 0)],
            false,
        ),
    ] {
        let mut turn = Turn::default();
        for (name, args, result) in &steps {
            turn.note_lint(name, args, result);
        }
        let mut messages = vec![];
        assert_eq!(
            turn.carry_on("Done", None, false, &mut messages),
            asked,
            "{steps:?}"
        );
        if asked {
            let note = messages[1]["content"].as_str().unwrap();
            assert!(note.contains("no linter has passed"), "{note}");
            assert!(!note.contains("Open tasks"), "{note}");
        }
        // With nothing new done since, the answer stands.
        assert!(!turn.carry_on("Done", None, false, &mut messages));
    }
}

#[test]
fn failing_lint_comes_back_while_work_continues_and_stops_after_three() {
    let mut turn = Turn::default();
    let (args, ok) = (json!({"path":"main.rs"}), json!({"ok":true}));
    turn.note_lint("write_file", &args, &ok);
    for _ in 0..3 {
        assert!(turn.carry_on("Done", None, false, &mut vec![]));
        assert!(!turn.carry_on("Done", None, false, &mut vec![]));
        turn.note_lint(
            "run_command",
            &json!({"command":"cargo clippy"}),
            &json!({"ok":false,"started":true,"exit_code":101}),
        );
    }
    assert!(!turn.carry_on("Done", None, false, &mut vec![]));
}

#[test]
fn a_linter_whose_result_is_hidden_is_asked_for_again_only_after_new_code() {
    let mut turn = Turn::default();
    let (args, ok) = (json!({"path":"main.py"}), json!({"ok":true}));
    let hidden = json!({"command":"ruff check main.py; echo \"exit=$?\""});
    let ended = json!({"ok":true,"started":true,"exit_code":0});
    turn.note_lint("write_file", &args, &ok);
    assert!(turn.carry_on("Done", None, false, &mut vec![]));
    turn.note_lint("run_command", &hidden, &ended);
    // The model has read what the linter said.
    assert!(!turn.carry_on("Done", None, false, &mut vec![]));
    turn.note_lint("write_file", &args, &ok);
    assert!(turn.carry_on("Done", None, false, &mut vec![]));
}

#[test]
fn the_lint_reminder_puts_the_user_first_and_ends_with_a_refusal() {
    let mut turn = Turn::default();
    turn.note_lint(
        "write_file",
        &json!({"path":"main.rs"}),
        &json!({"ok":true}),
    );
    let asked = "Fix the sign. Do not run commands.";
    let mut messages = vec![
        json!({"role":"system"}),
        json!({"role":"user","content":asked}),
    ];
    assert!(turn.carry_on("Done", None, false, &mut messages));
    let note = messages[3]["content"].as_str().unwrap();
    let (first, rest) = note.split_once("Otherwise").unwrap();
    assert!(first.contains(asked), "{note}");
    assert!(first.contains("not to run commands"), "{note}");
    assert!(!first.contains("formatter"), "{note}");
    assert!(rest.contains("formatter"), "{note}");
    turn.note_lint(
        "run_command",
        &json!({"command":"cargo clippy"}),
        &json!({"ok":false,"started":false,"category":"denied"}),
    );
    assert!(!turn.carry_on("Done", None, false, &mut vec![]));
}

#[test]
fn larger_code_work_is_audited_once_after_its_tasks() {
    let ok = json!({"ok":true});
    let mut turn = Turn::default();
    for path in ["a.md", "b.md", "c.md", "a.py", "b.py"] {
        turn.note_lint("write_file", &json!({"path":path}), &ok);
    }
    let passed = json!({"ok":true,"started":true,"exit_code":0});
    turn.note_lint("run_command", &json!({"command":"ruff check"}), &passed);
    assert!(
        !turn.carry_on("Done", None, false, &mut vec![]),
        "two files"
    );

    let mut ui = Events::default();
    let row = |status: &str| json!({"content":"Build it","status":status});
    replace(
        &mut turn,
        &mut ui,
        json!([row("completed"), row("in_progress")]),
    );
    let mut messages = vec![];
    assert!(turn.carry_on("Done", None, false, &mut messages));
    let note = messages[1]["content"].as_str().unwrap();
    assert!(
        note.contains("Open tasks") && !note.contains("Audit"),
        "{note}"
    );
    replace(
        &mut turn,
        &mut ui,
        json!([row("completed"), row("completed")]),
    );
    assert!(turn.carry_on("Done", None, false, &mut messages));
    let note = messages[3]["content"].as_str().unwrap();
    assert!(note.contains("Audit your work"), "{note}");
    assert!(!turn.carry_on("Done", None, false, &mut messages));
}

#[test]
fn a_question_with_choices_reaches_the_user_without_a_reminder() {
    let mut turn = Turn {
        pending: 1,
        ..Default::default()
    };
    turn.note_lint("write_file", &json!({"path":"a.ts"}), &json!({"ok":true}));
    let ask = "The board works.\n\nWhich style?\n1. Neon, easiest to read (Recommended)\n2. Paper\n3. Wood";
    for id in [Some("reply-id"), None] {
        assert!(!turn.carry_on(ask, id, false, &mut vec![]));
    }
    assert!(turn.carry_on("Which style?", None, false, &mut vec![]));
}

#[test]
fn plan_cannot_override_a_terminal_stop() {
    let mut turn = Turn {
        pending: 1,
        ..Default::default()
    };
    let stop = json!({"ok":false,"ends":true,"reason":"cancelled","text":"Action cancelled."});
    turn.observe("run_command", &stop, true);
    assert_eq!(turn.stop.as_deref(), stop["text"].as_str());
    assert!(!turn.carry_on("Working", None, false, &mut vec![]));
}

#[test]
fn direct_guides_require_both_permissions_and_project_access_in_every_mode() {
    for deny in ["", "read_guide", "use_tools"] {
        let settings = denying(deny);
        for mode in ["plan", "read_only", "ask"] {
            let script = Abilities {
                documents: true,
                ..Abilities::default()
            };
            let chat = Abilities {
                saves_notes: true,
                serves_sites: true,
                ..script.clone()
            };
            let editor = Abilities::default();
            for (abilities, access) in [
                (&editor, false),
                (&editor, true),
                (&chat, true),
                (&script, true),
            ] {
                let schemas = tools::schemas(
                    &Given::default(),
                    &settings,
                    mode,
                    access,
                    abilities,
                    &|_| false,
                    &["guides".into()],
                );
                let allowed = access && deny.is_empty();
                for id in [
                    "project_repair",
                    "frontend_design",
                    "project_setup",
                    "testing",
                    "databases",
                    "game_design",
                    "rendered_ui",
                    "security_guidance",
                    "linting",
                    "documentation",
                ] {
                    assert_eq!(
                        validate(&schemas, "read_guide", &mut json!({"id":id})),
                        allowed
                    );
                }
                assert_eq!(
                    schemas
                        .iter()
                        .filter(|s| s["function"]["name"] == "read_guide")
                        .count(),
                    usize::from(allowed)
                );
                assert!(!validate(
                    &schemas,
                    "use_tools",
                    &mut json!({"groups":["guides"]})
                ));
                assert!(!validate(
                    &schemas,
                    "read_guide",
                    &mut json!({"id":"project_repair","offset":-1})
                ));
                assert!(!validate(
                    &schemas,
                    "read_guide",
                    &mut json!({"id":"unknown"})
                ));
            }
        }
    }
}

#[test]
fn only_missing_successful_guide_pages_get_one_reread() {
    let mut state = Turn::default();
    let guide = json!({"id":"frontend_design","target":"react","offset":24});
    let earlier = json!({"id":"frontend_design","target":"react","offset":0});
    let edit = json!({"mode":"append","path":"code","content":"x"});
    let denied = json!({"id":"documentation"});
    assert!(state.new_call("read_guide", &guide));
    assert!(state.new_call("read_guide", &earlier));
    assert!(state.new_call("read_guide", &denied));
    assert!(state.new_call("write_file", &edit));
    state.guide_delivered(&guide, "new", "page two");
    state.guide_delivered(&earlier, "old", "page one");
    let first = json!({"role":"tool","tool_call_id":"old","content":"page one"});
    let second = json!({"role":"tool","tool_call_id":"new","content":"page two"});
    state.visible_guides(&json!([first, second]));
    assert!(!state.new_call("read_guide", &guide));
    state.visible_guides(
        &json!([first,{"role":"tool","tool_call_id":"new","content":"page shortened"}]),
    );
    assert!(state.new_call("read_guide", &guide));
    assert!(!state.new_call("read_guide", &earlier));
    state.guide_delivered(&guide, "again", "page two");
    state.visible_guides(&json!([]));
    assert!(!state.new_call("read_guide", &guide));
    assert!(state.new_call("read_guide", &earlier));
    assert!(!state.new_call("read_guide", &denied));
    assert!(!state.new_call("write_file", &edit));
}

#[test]
fn equivalent_guide_pages_share_the_same_retry_budget() {
    let mut state = Turn::default();
    let args = json!({"id":"project_repair"});
    let explicit = json!({"id":"project_repair","target":"react","offset":0});
    assert!(state.new_call("read_guide", &args));
    assert!(!state.new_call("read_guide", &explicit));
    state.guide_delivered(&args, "first", "content");
    state.visible_guides(&json!([]));
    assert!(state.new_call("read_guide", &explicit));
    state.guide_delivered(&explicit, "second", "content");
    state.visible_guides(&json!([]));
    assert!(!state.new_call("read_guide", &args));
    assert!(state.new_call("read_guide", &json!({"id":"frontend_design"})));
    assert!(!state.new_call(
        "read_guide",
        &json!({"id":"frontend_design","target":"web"})
    ));
    assert!(state.new_call(
        "read_guide",
        &json!({"id":"frontend_design","target":"react"})
    ));
}

#[test]
fn steering_resets_scope_without_resetting_a_real_denial() {
    let mut turn = Turn {
        edit_requested: Some(intent::Vote::Answer),
        ..Turn::default()
    };
    for name in ["run_command", "write_file", "workspace_write"] {
        assert!(turn.vetoed(name));
        assert!(!turn.offered(name));
    }
    assert!(turn.offered("read_guide"));
    assert!(turn.offered("web_read"));
    assert!(turn.offered("web_search"));
    turn.interactive_auto = true;
    assert!(turn.offered("write_file"));
    assert!(turn.offered("run_command"));
    assert!(!turn.offered("workspace_write"));
    turn.steered();
    assert!(turn.offered("write_file"));
    assert!(turn.edit_requested.is_none());
    turn.denied = true;
    turn.steered();
    assert!(!turn.offered("write_file"));
    assert!(!turn.offered("run_command"));
}

#[test]
fn blocked_searches_stop_without_blocking_independent_work() {
    let mut turn = Turn::default();
    let blocked = json!({"ok":false,"reason":"blocked","dispatched":true});
    for _ in 0..2 {
        turn.observe("web_search", &blocked, true);
    }
    assert!(turn.offered("web_search"));
    turn.observe("web_search", &json!({"ok":true}), true);
    for _ in 0..2 {
        turn.observe("web_search", &blocked, true);
    }
    assert!(turn.offered("web_search"));
    turn.observe("web_search", &blocked, true);
    assert!(!turn.offered("web_search"));
    assert!(turn.offered("read_file"));
    assert!(turn.offered("web_read"));
    assert!(!turn.report_only());
    turn.steered();
    assert!(turn.offered("web_search"));
    turn.denied = true;
    turn.steered();
    assert!(!turn.offered("web_search"));
}

#[test]
fn the_first_part_of_a_guide_is_the_same_read_with_or_without_its_number() {
    let mut turn = Turn::default();
    assert!(turn.new_call("read_skill", &json!({"name":"security"})));
    assert!(!turn.new_call("read_skill", &json!({"name":"security","part":1})));
    assert!(turn.new_call("read_skill", &json!({"name":"security","part":2})));
    assert!(!turn.new_call("read_skill", &json!({"part":2,"name":"security"})));
}

#[test]
fn inspection_progress_tracks_pages_revisions_and_direction_but_keeps_denials() {
    let mut turn = Turn::default();
    let args = json!({"path":"demo"});
    let mut page = json!({"ok":true,"path":"demo","text":"same","next_offset":4,"revision":"a"});
    assert!(turn.new_call("read_file", &args));
    assert!(!turn.stagnant("read_file", &json!({}), &page));
    assert!(turn.stagnant("read_file", &json!({}), &page));
    page["next_offset"] = json!(8);
    assert!(!turn.stagnant("read_file", &json!({}), &page));
    page["revision"] = json!("b");
    assert!(!turn.stagnant("read_file", &json!({}), &page));
    assert!(!turn.stagnant("read_guide", &json!({}), &json!({"ok":true})));
    turn.denied = true;
    turn.steered();
    assert!(turn.new_call("read_file", &args));
    assert!(!turn.stagnant("read_file", &json!({}), &page));
    assert!(!turn.offered("write_file"));
}

#[test]
fn searching_after_a_partial_read_or_revision_change_can_still_add_evidence() {
    let mut turn = Turn::default();
    let partial = json!({"ok":true,"path":"x","revision":"r","text":"tail","truncated":false});
    let result =
        |rev: &str| json!({"ok":true,"entries":[{"path":"x","revision":rev}],"text":"match"});
    assert!(!turn.stagnant("read_file", &json!({"offset":4}), &partial));
    assert!(!turn.stagnant("search_files", &json!({}), &result("r")));
    let full = json!({"ok":true,"path":"x","revision":"r","text":"all","truncated":false});
    assert!(!turn.stagnant("read_file", &json!({}), &full));
    assert!(!turn.stagnant("search_files", &json!({}), &result("new")));
}

#[test]
fn a_different_search_that_finds_nothing_is_progress_and_the_same_one_is_not() {
    let mut turn = Turn::default();
    let nothing = json!({"ok":true,"path":"","entries":[],"text":"No entries."});
    for query in ["tides", "moon", "harbour"] {
        assert!(!turn.stagnant("search_files", &json!({"query":query}), &nothing));
    }
    assert!(turn.stagnant("search_files", &json!({"query":"moon"}), &nothing));
}

#[test]
fn web_lookup_stagnation_tracks_failures_and_repeated_results() {
    let mut turn = Turn::default();
    let failed = json!({"ok":false,"started":true,"reason":"failed","text":"Could not open"});
    assert!(!turn.stagnant("web_read", &json!({"url":"https://example.org/a"}), &failed));
    assert!(turn.stagnant("web_read", &json!({"url":"https://example.org/a"}), &failed));
    assert!(!turn.stagnant("web_search", &json!({"query":"a"}), &failed));
    assert!(turn.stagnant("web_search", &json!({"query":"a"}), &failed));
    let first = json!({"ok":true,"text":"1. Result\n   https://example.org/ref"});
    let second = json!({"ok":true,"text":"1. Other\n   https://example.org/other"});
    assert!(!turn.stagnant("web_search", &json!({"query":"a"}), &first));
    assert!(turn.stagnant("web_search", &json!({"query":"b"}), &first));
    assert!(!turn.stagnant("web_search", &json!({"query":"c"}), &second));
    let page = json!({"ok":true,"text":"Venus is the second planet."});
    assert!(!turn.stagnant("web_read", &json!({"url":"https://example.org/ref"}), &page));
    assert!(turn.stagnant(
        "web_read",
        &json!({"url":"https://example.org/ref","find":"Venus"}),
        &page
    ));
    let header_a =
        json!({"ok":true,"text":"Results for 'query one':\n1. News\n   https://example.org/news"});
    let header_b =
        json!({"ok":true,"text":"Results for 'query two':\n1. News\n   https://example.org/news"});
    assert!(!turn.stagnant("web_search", &json!({"query":"query one"}), &header_a));
    assert!(turn.stagnant("web_search", &json!({"query":"query two"}), &header_b));
    for reason in ["denied", "action_limit"] {
        assert!(turn.stagnant(
            "run_command",
            &json!({"command":"python main.py"}),
            &json!({"ok":false,"started":false,"reason":reason})
        ));
    }
}

#[test]
fn duplicate_web_search_and_guessed_urls_hint_unread_search_results() {
    let mut turn = Turn::default();
    let res = json!({
        "ok": true,
        "text": "Results for 'q1':\n1. Field News (example.org)\n   https://example.org/news\n   Snippet."
    });
    assert_eq!(
        turn.web_retry_hint("web_search", &json!({"query":"q1"}), &res, false),
        None
    );
    assert!(
        turn.web_retry_hint("web_search", &json!({"query":"q2"}), &res, true)
            .is_some()
    );
    let failed = json!({"ok":false,"started":true,"reason":"failed","text":"Could not open."});
    assert!(
        turn.web_retry_hint(
            "web_read",
            &json!({"url":"https://guessed.example/nope"}),
            &failed,
            true
        )
        .is_some()
    );
    assert_eq!(
        turn.web_retry_hint(
            "web_read",
            &json!({"url":"https://example.org/news"}),
            &json!({"ok":true,"text":"Body"}),
            false
        ),
        None
    );
    assert_eq!(
        turn.web_retry_hint("web_search", &json!({"query":"q3"}), &res, true),
        None
    );
}

#[test]
fn a_summary_allows_each_look_up_once_more_and_never_an_action() {
    let mut turn = Turn::default();
    let page = json!({"url":"https://example.org/"});
    let write = json!({"path":"a","content":"b"});
    for name in ["web_read", "web_search", "read_file"] {
        assert!(turn.new_call(name, &page));
        assert!(!turn.new_call(name, &page));
    }
    assert!(turn.new_call("write_file", &write));
    turn.condensed();
    assert!(turn.new_call("web_read", &page));
    assert!(turn.new_call("web_search", &page));
    assert!(!turn.new_call("write_file", &write));
    turn.condensed();
    assert!(!turn.new_call("web_read", &page));
    assert!(turn.new_call("read_file", &page));
    // New direction from the user frees them again.
    turn.steered();
    assert!(turn.new_call("web_read", &page));
}

#[test]
fn a_rebuilt_page_can_be_opened_again() {
    let dir = tempfile::tempdir().unwrap();
    let (root, state) = (dir.path().join("work"), dir.path().join("state"));
    std::fs::create_dir(&root).unwrap();
    jarvis_local::trust(&root, &state).unwrap();
    let local = jarvis_local::Local::new(root, state, "012345abcdef", "yolofr", false).unwrap();
    let mut turn = Turn::default();
    let page = json!({"path":"dist"});
    assert!(turn.new_call("preview_open", &page));
    assert!(!turn.new_call("preview_open", &page));
    let build = json!({"command":"bun run build"});
    turn.file_revision(
        &|path| local.revision_key(path),
        "run_command",
        &build,
        &json!({"started":true}),
    );
    assert!(turn.new_call("preview_open", &page));
    // A preview closes by itself after a while. Then opening it again is no repeat either.
    let key = json!({"handle":"old","action":"key"});
    turn.file_revision(
        &|path| local.revision_key(path),
        "preview_interact",
        &key,
        &json!({"ok":true}),
    );
    assert!(!turn.new_call("preview_open", &page));
    turn.file_revision(
        &|path| local.revision_key(path),
        "preview_interact",
        &key,
        &json!({"ok":false}),
    );
    assert!(turn.new_call("preview_open", &page));
}

#[test]
fn a_replacement_that_was_questioned_may_be_sent_again() {
    let mut turn = Turn::default();
    let whole = json!({"path":"app","mode":"write","content":"one"});
    let key = |path: &str| Some(path.to_owned());
    for reason in ["invalid", "review"] {
        turn.new_call("write_file", &whole);
        let refused = json!({"ok":false,"reason":reason});
        turn.file_revision(&key, "write_file", &whole, &refused);
        assert_eq!(turn.new_call("write_file", &whole), reason == "review");
        // Question after question about other texts ends like any other batch that did nothing.
        assert!(turn.stagnant("write_file", &whole, &refused));
    }
}

#[test]
fn a_command_runs_again_once_something_changed() {
    let dir = tempfile::tempdir().unwrap();
    let (root, state) = (dir.path().join("work"), dir.path().join("state"));
    std::fs::create_dir(&root).unwrap();
    let local = jarvis_local::Local::new(root, state, "012345abcdef", "yolo", false).unwrap();
    let mut turn = Turn::default();
    let test = json!({"command":"cargo test"});
    let ran = json!({"started":true,"ok":false});
    assert!(turn.new_call("run_command", &test));
    turn.file_revision(&|path| local.revision_key(path), "run_command", &test, &ran);
    assert!(!turn.new_call("run_command", &test));
    // A failed edit changed nothing. A saved one, another command or the user's word did.
    let edit = json!({"path":"code","mode":"edit"});
    turn.file_revision(
        &|path| local.revision_key(path),
        "write_file",
        &edit,
        &json!({"ok":false}),
    );
    assert!(!turn.new_call("run_command", &test));
    turn.file_revision(
        &|path| local.revision_key(path),
        "write_file",
        &edit,
        &json!({"ok":true}),
    );
    assert!(turn.new_call("run_command", &test));
    let install = json!({"command":"cargo fetch"});
    assert!(turn.new_call("run_command", &install));
    turn.file_revision(
        &|path| local.revision_key(path),
        "run_command",
        &install,
        &json!({"started":true}),
    );
    assert!(!turn.new_call("run_command", &install));
    assert!(turn.new_call("run_command", &test));
    turn.steered();
    assert!(turn.new_call("run_command", &test));
}

#[test]
fn a_task_list_left_behind_is_shown_to_the_model_again() {
    let conv = Conversation::new(std::path::Path::new("."), "low", 0.0);
    let mut turn = Turn {
        plan_entries: Some(vec![
            json!({"content":"Set up","status":"in_progress"}),
            json!({"content":"Test it","status":"pending"}),
        ]),
        ..Default::default()
    };
    // Reading comes first and is no progress yet. After a change, a round of it is one step.
    for _ in 0..9 {
        assert_eq!(turn.stale_list("read_file", true, &conv), None);
    }
    for _ in 0..7 {
        assert_eq!(turn.stale_list("run_command", true, &conv), None);
    }
    assert_eq!(turn.stale_list("read_file", false, &conv), None);
    let note = turn.stale_list("read_file", true, &conv).unwrap();
    assert!(note.contains("- [>] Set up\n- [ ] Test it"), "{note}");
    assert_eq!(turn.stale_list("write_file", true, &conv), None);
    assert_eq!(turn.stale_list("todo_write", true, &conv), None);
    // It waits for the last call of a group.
    for _ in 0..9 {
        assert_eq!(turn.stale_list("write_file", false, &conv), None);
    }
    turn.plan_entries = Some(vec![json!({"content":"Set up","status":"completed"})]);
    assert_eq!(turn.stale_list("write_file", true, &conv), None);
}

#[test]
fn a_second_search_in_vain_is_told_to_doubt_what_it_assumes() {
    let mut turn = Turn::default();
    let query = |sql: &str| json!({"command":format!("sqlite3 shop.db \"{sql}\"")});
    let none = json!({"ok":true,"exit_code":0,"text":"exit 0"});
    let some = json!({"ok":true,"exit_code":0,"text":"exit 0\n12|Lamp"});
    let empty = json!({"ok":true,"entries":[],"text":"No entries."});
    let ask = "select * from goods where id = 12";
    let listed = json!({"ok":true,"entries":[{"path":"shop.db"}],"text":"shop.db"});
    let mut hint =
        |name: &str, args: &Value, result: &Value| turn.fruitless_hint(name, args, result);
    assert_eq!(hint("run_command", &query(ask), &none), None);
    // Looking around in between changes nothing.
    assert_eq!(hint("list_files", &json!({}), &listed), None);
    let second = hint("search_files", &json!({"query":"12"}), &empty);
    assert_eq!(second, Some(notes::NOTHING_FOUND));
    assert_eq!(hint("run_command", &query(ask), &none), None);
    for _ in 0..2 {
        assert_eq!(
            hint("run_command", &query(ask), &none),
            Some(notes::STOP_LOOKING)
        );
    }
    // Whatever finds something ends it.
    assert_eq!(
        hint("run_command", &query("select name from goods"), &some),
        None
    );
    assert_eq!(hint("run_command", &query(ask), &none), None);
    // A quiet command that looks for nothing is no search.
    assert_eq!(
        hint("run_command", &json!({"command":"mkdir out"}), &none),
        None
    );
    let grep = json!({"command":"grep -r lamp ."});
    let nothing = json!({"ok":false,"exit_code":1,"text":"exit 1"});
    assert_eq!(
        hint("run_command", &grep, &nothing),
        Some(notes::NOTHING_FOUND)
    );
    // After a change, finding nothing is what was hoped for.
    turn.touched.push("lamp.py".into());
    for _ in 0..4 {
        assert_eq!(turn.fruitless_hint("run_command", &grep, &nothing), None);
    }
}
