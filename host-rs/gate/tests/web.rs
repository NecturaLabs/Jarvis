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
