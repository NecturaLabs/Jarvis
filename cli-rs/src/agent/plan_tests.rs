use super::*;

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

fn offered(config: &str) -> Vec<Value> {
    let profile = Profile {
        config: PathBuf::new(),
        state: PathBuf::new(),
        cache: PathBuf::new(),
        settings: config.parse().unwrap(),
    };
    tools::schemas(
        &profile,
        "read_only",
        false,
        "editor",
        &jarvis_media::Media::new(PathBuf::new()),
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
    let disabled = offered("[boundaries.classes]\ntodo_write='deny'");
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
fn plan_cannot_override_a_terminal_stop() {
    let mut turn = Turn {
        pending: 1,
        ..Default::default()
    };
    let stop = json!({"ok":false,"ends":true,"reason":"unresolved_action","text":"No automatic retry is scheduled."});
    turn.observe("run_command", &stop, true, false);
    assert_eq!(turn.stop.as_deref(), stop["text"].as_str());
    assert!(!turn.carry_on("Working", None, false, &mut vec![]));
}

#[test]
fn skipped_check_only_allows_inspection_with_work_left() {
    let result = json!({"ok":false,"ends":true,"reason":"shell_check","text":"Check not started."});
    for (pending, last) in [(0, false), (1, true), (1, false)] {
        let mut turn = Turn {
            pending,
            ..Default::default()
        };
        turn.observe("run_command", &result, true, last);
        if pending == 0 || last {
            assert_eq!(turn.stop.as_deref(), Some("Check not started."));
            continue;
        }
        assert!(turn.inspection_only);
        assert!(turn.stop.is_none());
        for tool in tools::CATALOG["tools"].as_array().unwrap() {
            let name = tool["schema"]["function"]["name"].as_str().unwrap();
            assert_eq!(
                turn.offered(name),
                matches!(
                    name,
                    "no_action" | "todo_write" | "read_file" | "list_files" | "search_files"
                ),
                "{name}"
            );
        }
    }
}
