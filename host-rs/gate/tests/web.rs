//! What the user's words allow in a web chat, held to the cases shared with Python
//! (`contracts/cases/gate_web.json`).

mod driver;

use jarvis_gate::web::{
    Task,
    allow::Work,
    check::{Check, Now, Reply, Step},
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
    for step in [
        check.turn(&now, |_| true),
        check.answered(&answer, &now, |_| true),
    ] {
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
    assert!(matches!(check.turn(&now, |_| false), Step::Ask { .. }));
    assert!(matches!(check.begin(&now), Step::TakeTurn));
    assert!(matches!(check.turn(&now, |_| false), Step::Ask { .. }));
    let answer = says(&json!({"label": "READ", "no_changes": true}));
    let done = check.answered(&answer, &now, |_| false);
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
    assert_eq!(asks(check.turn(&when(0.0), |_| false)), 12.0);
    // What it is asked again has only the time that is left.
    assert_eq!(asks(check.answered(&cut, &when(4.0), |_| false)), 8.0);
    let done = check.answered(&late, &when(13.0), |_| false);
    assert!(matches!(done, Step::Done(label) if label == "UNFINISHED"));
    assert_eq!(check.metrics["status"], "timeout");
    // A model with less patience than the check is asked for no longer than that.
    for (clock_s, status) in [(1.9, "failed"), (2.1, "timeout")] {
        let mut check = Check::new(Work::default(), &[], ("", ""), 2.0);
        check.begin(&when(0.0));
        assert_eq!(asks(check.turn(&when(0.0), |_| false)), 2.0);
        let done = check.answered(&Reply::Failed, &when(clock_s), |_| false);
        assert!(matches!(done, Step::Done(label) if label == "UNFINISHED"));
        assert_eq!(check.metrics["status"], status, "{clock_s}");
    }
}

#[test]
fn a_folder_is_found_in_the_longest_words() {
    let work = Work {
        root: "/workspace".into(),
        ..Work::default()
    };
    let mut check = Check::new(work, &[], ("", ""), 600.0);
    let words = format!("{}Fix it in shop.", "a ".repeat(400_000));
    let now = at(&words);
    check.begin(&now);
    check.turn(&now, |_| false);
    let answer = says(&json!({"label": "CHANGE", "project": "shop"}));
    check.answered(&answer, &now, |_| false);
    assert_eq!(check.work.project(), "shop");
    assert!(!check.work.in_project("other/config.json"));
}

#[test]
fn a_limit_that_names_no_folder_holds_to_what_the_user_named() {
    let limited = |words: &str| {
        let mut work = Work {
            root: "/srv/files".into(),
            ..Work::default()
        };
        work.task.set("words", words);
        work.task.set("only_project", "yes");
        work
    };
    let may = |work: &Work, tool: &str, args: Value| {
        let answer = work.answer("CHANGE", tool, args.as_object().unwrap());
        (answer["ok"] == true, answer["read_only"] == true)
    };
    let one = limited("Change only plans/notes.md, nothing else.");
    let write = |path: &str| json!({"path": path, "content": "x"});
    assert_eq!(
        may(&one, "write_file", write("plans/notes.md")),
        (true, false)
    );
    for path in ["plans/other.md", "shop/index.html", "."] {
        assert_eq!(
            may(&one, "write_file", write(path)),
            (false, false),
            "{path}"
        );
    }
    let command = || json!({"command": "make"});
    assert_eq!(may(&one, "run_command", command()), (true, true));

    let all = limited("Change files only in /workspace.");
    assert_eq!(
        may(&all, "write_file", write("shop/index.html")),
        (true, false)
    );
    assert_eq!(may(&all, "run_command", command()), (true, false));
}
