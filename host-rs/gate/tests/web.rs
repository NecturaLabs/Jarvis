//! What the user's words allow in a web chat, held to the cases shared with Python
//! (`contracts/cases/gate_web.json`).

mod driver;

use jarvis_gate::web::{
    Task,
    allow::{Work, is_misplaced},
    check::{Check, Message, Now, Reply, Step, digest},
};
use serde_json::{Map, Value, json};

fn cases(group: &str) -> Vec<Value> {
    let cases = include_str!("../../../contracts/cases/gate_web.json");
    let cases: Value = serde_json::from_str(cases).expect("the cases are JSON");
    cases[group].as_array().unwrap().clone()
}

fn hold(group: &str, answer: fn(&Value) -> Value) {
    let cases = cases(group);
    let mut wrong = vec![];
    for case in &cases {
        let (answer, wanted) = (answer(case), &case["answer"]);
        if answer != *wanted {
            wrong.push(format!("{}\n  {answer}\n  {wanted}", case["name"]));
        }
    }
    let count = wrong.len();
    assert!(
        wrong.is_empty(),
        "{count} of {}\n{}",
        cases.len(),
        wrong.join("\n")
    );
}

#[test]
fn an_action_is_held_to_the_users_words_as_the_shared_case_says() {
    hold("changes", driver::change);
}

#[test]
fn what_the_words_allow_is_read_as_the_shared_case_says() {
    hold("checks", driver::check);
}

#[test]
fn a_standing_instruction_is_kept_as_the_shared_case_says() {
    hold("instructions", driver::instruction);
}

#[test]
fn the_model_is_asked_the_question_of_the_shared_cases() {
    for case in cases("questions") {
        let question = driver::begun(&case).question(case["words"].as_str().unwrap());
        assert_eq!(
            question.to_string(),
            case["question"].to_string(),
            "{}",
            case["name"]
        );
    }
}

#[test]
fn nothing_goes_on_without_a_question_that_was_asked() {
    let mut check = Check::new(Work::default(), &[], ("", ""), 600.0);
    let now = Now {
        words: "Build it",
        cancelled: false,
        left_s: 60.0,
        clock_s: 0.0,
    };
    let answer = Reply::Said(json!({}));
    for step in [check.turn(&now), check.answered(&answer, &now)] {
        assert!(matches!(step, Step::Done(label) if label == "READ"));
    }
    assert_eq!(check.work.task, Task::default());
    let _: Map<String, Value> = check.metrics;
}

fn at(words: &str) -> Now<'_> {
    Now {
        words,
        cancelled: false,
        left_s: 60.0,
        clock_s: 0.0,
    }
}

fn says(fields: &Value) -> Reply {
    let function = json!({"name": "workspace_intent", "arguments": fields.to_string()});
    Reply::Said(json!({
        "finish_reason": "tool_calls", "content": null,
        "tool_calls": [{"type": "function", "function": function}],
    }))
}

#[test]
fn a_second_call_is_not_let_through_while_the_model_is_asked() {
    let mut check = Check::new(Work::default(), &[], ("", ""), 600.0);
    let now = at("Only look. Change nothing.");
    assert!(matches!(check.begin(&now), Step::TakeTurn));
    assert!(matches!(check.begin(&now), Step::TakeTurn));
    assert!(matches!(check.turn(&now), Step::Ask { .. }));
    assert!(matches!(check.begin(&now), Step::TakeTurn));
    assert!(matches!(check.turn(&now), Step::Ask { .. }));
    let answer =
        says(&json!({"label": "READ", "no_changes": true, "limit_words": "Change nothing"}));
    let done = check.answered(&answer, &now);
    assert!(matches!(done, Step::Done(label) if label == "READ"));
    // What was decided about these words holds, and the model is not asked again.
    assert!(matches!(check.begin(&now), Step::Done(label) if label == "READ"));
    assert!(check.work.task.is("no_changes"));
}

#[test]
fn an_answer_that_comes_late_counts_as_none() {
    let cut = Reply::Said(json!({"finish_reason": "length", "content": "CHANGE"}));
    let late = says(&json!({"label": "CHANGE"}));
    let when = |clock_s| Now {
        clock_s,
        ..at("Write it.")
    };
    let asks = |step: Step| match step {
        Step::Ask { seconds, .. } => seconds,
        Step::TakeTurn | Step::Done(_) => panic!("the model is not asked"),
    };
    let mut check = Check::new(Work::default(), &[], ("", ""), 600.0);
    check.begin(&when(0.0));
    assert_eq!(asks(check.turn(&when(0.0))), 12.0);
    // What it is asked again has only the time that is left.
    assert_eq!(asks(check.answered(&cut, &when(4.0))), 8.0);
    let done = check.answered(&late, &when(13.0));
    assert!(matches!(done, Step::Done(label) if label == "UNFINISHED"));
    assert_eq!(check.metrics["status"], "timeout");
    // A model with less patience than the check is asked for no longer than that.
    for (clock_s, status) in [(1.9, "failed"), (2.1, "timeout")] {
        let mut check = Check::new(Work::default(), &[], ("", ""), 2.0);
        check.begin(&when(0.0));
        assert_eq!(asks(check.turn(&when(0.0))), 2.0);
        let done = check.answered(&Reply::Failed, &when(clock_s));
        assert!(matches!(done, Step::Done(label) if label == "UNFINISHED"));
        assert_eq!(check.metrics["status"], status, "{clock_s}");
    }
}

#[test]
fn only_a_limit_that_the_user_said_stops_anything() {
    let said = |text: &str| Message {
        role: "user".into(),
        content: text.into(),
        stopped: false,
        acted: false,
    };
    let limits = |before: &str, words: &str, claim: Value| {
        let reply = Message {
            role: "assistant".into(),
            ..said("I began.")
        };
        let history = [said(before), reply];
        let left = digest(before);
        let mut check = Check::new(Work::default(), &history, (&left, &left), 600.0);
        let now = at(words);
        check.begin(&now);
        check.turn(&now);
        check.answered(&says(&claim), &now);
        let is = |limit| check.work.task.is(limit);
        (is("no_commands"), is("no_changes"))
    };
    let review = "also review your work beforehand";
    let share = "public artifact it please";
    let both = |quote: &str, goes_on: bool, site: &str| {
        json!({"label": "CHANGE", "site": site, "public_request": share, "no_commands": true,
            "no_changes": true, "limit_words": quote, "continuation": goes_on})
    };
    // A guess: no words for it, or those of the message before.
    assert_eq!(
        limits(review, share, both("", false, "public")),
        (false, false)
    );
    assert_eq!(
        limits(review, share, both(review, false, "public")),
        (false, false)
    );
    // What goes on keeps its limits, but a wish for a change now is no wish for none.
    let earlier = "Look at the page, no commands and no edits";
    assert_eq!(
        limits(
            earlier,
            "go on",
            both("no commands and no edits", true, "none")
        ),
        (true, true)
    );
    assert_eq!(
        limits(
            earlier,
            share,
            both("no commands and no edits", true, "public")
        ),
        (true, false)
    );
    // The user's own words now.
    let now = "Say what is wrong with it, but change nothing and run nothing";
    let quote = "change nothing and run nothing";
    assert_eq!(
        limits(review, now, both(quote, false, "none")),
        (true, true)
    );
}

#[test]
fn only_a_page_among_the_artifacts_is_misplaced() {
    for (name, path, is_one) in [
        ("write_file", "artifacts/html/tides.html", true),
        ("write_file", "/workspace/./artifacts/tides.HTM", true),
        ("write_file", "artifacts/notes/tides.md", false),
        ("write_file", "site/artifacts/tides.html", false),
        ("write_file", "/artifacts/tides.html", false),
        ("artifact_update", "artifacts/html/tides.html", false),
    ] {
        assert_eq!(is_misplaced(name, path), is_one, "{name} {path}");
    }
}

#[test]
fn what_the_words_rule_out_stops_no_edit_and_no_command() {
    let mut work = Work {
        root: "/srv/files".into(),
        ..Work::default()
    };
    for limit in ["no_changes", "no_commands", "only_project"] {
        work.task.set(limit, "yes");
    }
    let answer = |tool: &str, args: Value| work.answer(tool, args.as_object().unwrap());
    assert_eq!(
        answer("run_command", json!({"command": "make"})),
        json!({"ok": true})
    );
    let write = |path: &str| json!({"path": path, "content": "x"});
    for path in ["notes.md", "/workspace/shop/index.html", "a/b.txt"] {
        assert_eq!(
            answer("write_file", write(path)),
            json!({"ok": true}),
            "{path}"
        );
    }
    for path in [
        "../notes.md",
        "/etc/hosts",
        "a/../b.txt",
        "shop/../../notes.md",
    ] {
        assert_eq!(
            answer("write_file", write(path))["reason"],
            "target",
            "{path}"
        );
    }
}
