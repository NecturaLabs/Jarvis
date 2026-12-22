//! A request that has used up its steps or calls still ends with an answer.
use super::{
    fake::{Fake, Person, World, calls, chat, person, say},
    *,
};
use std::rc::Rc;

const OVER: &str = "That needed more steps than one request may take, so I stopped.";

fn limited(answers: Vec<Value>, steps: usize, most: usize) -> (Runtime<Fake>, Rc<World>) {
    let (mut rt, world) = chat(answers);
    rt.abilities.unlimited = false;
    rt.host.settings.max_steps = steps;
    rt.host.settings.max_tool_calls = most;
    (rt, world)
}
fn read(n: usize) -> (&'static str, Value) {
    ("read_file", json!({"path":format!("{n}.md")}))
}
fn ask(rt: &mut Runtime<Fake>) -> String {
    rt.turn("Read it", &AtomicBool::new(false), &mut person(|_| "once"))
        .unwrap()
}
fn cut_call() -> Value {
    let mut reply = calls(&[read(2)]);
    reply["choices"][0]["finish_reason"] = json!("length");
    reply
}

#[test]
fn whatever_the_last_step_brings_the_request_ends_with_an_answer() {
    let recorded = calls(&[("no_action", json!({"reply":"High at nine."}))]);
    for (last, wanted) in [
        (say("High at nine."), "High at nine."),
        (recorded, "High at nine."),
        // Nothing was sent, and there is no second try.
        (say("I sent the email."), "I couldn't confirm"),
        (say(""), OVER),
        (cut_call(), OVER),
        (calls(&[read(2)]), OVER),
    ] {
        let script = vec![calls(&[read(1)]), last.clone(), say("never asked for")];
        let (mut rt, world) = limited(script, 2, 50);
        let said = ask(&mut rt);
        assert!(said.contains(wanted), "{last}: {said}");
        assert!(!said.contains("never"), "{last}: {said}");
        assert_eq!(world.ran.borrow().len(), 1, "{last}");
        let turn = world.saved.borrow().last().unwrap().clone();
        assert_eq!(turn["request"], "Read it");
    }
}

#[test]
fn a_call_that_came_too_late_leaves_a_receipt() {
    let script = vec![calls(&[read(1)]), calls(&[read(2), read(3)])];
    let (mut rt, _) = limited(script, 2, 50);
    ask(&mut rt);
    let reasons: Vec<_> = rt
        .receipts
        .iter()
        .map(|row| row["reason"].clone())
        .collect();
    assert_eq!(reasons[1..], [json!("limit"), json!("limit")]);
}

#[test]
fn the_only_step_and_the_only_call_are_answered_too() {
    let (mut rt, world) = limited(vec![calls(&[read(1)]), say("High at nine.")], 1, 50);
    assert_eq!(ask(&mut rt), "High at nine.");
    let asked = world.asked.borrow();
    assert!(asked[1]["tools"].is_null());
    assert!(asked[1]["messages"].to_string().contains("the last step"));
    // More calls at once than are allowed: the first ones run.
    let both = calls(&[read(1), read(2)]);
    let (mut rt, world) = limited(vec![both, say("High at nine.")], 9, 1);
    assert_eq!(ask(&mut rt), "High at nine.");
    assert_eq!(world.ran.borrow().len(), 1);
}

/// Adds words while the second reply is written.
struct Late(Person<fn(&Value) -> &'static str>, Rc<World>, bool);
impl Interaction for Late {
    fn emit(&mut self, event: Value) {
        self.0.emit(event);
    }
    fn approve(&mut self, _: Value) -> String {
        "once".into()
    }
    fn steer(&mut self) -> Vec<String> {
        if self.2 || self.1.asked.borrow().len() < 2 {
            return vec![];
        }
        self.2 = true;
        vec!["In feet".into()]
    }
}

#[test]
fn words_added_during_the_last_answer_are_answered() {
    let script = vec![calls(&[read(1)]), say("Two metres."), say("Seven feet.")];
    let (mut rt, world) = limited(script, 2, 50);
    let mut ui = Late(person(|_| "once"), world.clone(), false);
    let said = rt
        .turn("Read it", &AtomicBool::new(false), &mut ui)
        .unwrap();
    assert_eq!(said, "Seven feet.");
    assert!(world.asked.borrow()[2]["tools"].is_null());
}

fn again(rt: &mut Runtime<Fake>, state: Value) -> Result<String> {
    let asked = Asked {
        input: "Read it",
        typed: "Read it",
        references: &[],
        beside: "",
        submission: Submission::default(),
    };
    let go = AtomicBool::new(false);
    rt.resume(state, Since::default(), asked, &go, &mut person(|_| "once"))
}

#[test]
fn a_restart_keeps_what_is_used_up_and_says_so_again() {
    // The correction of a rejected answer goes with it, and what follows it as well.
    let script = vec![
        calls(&[read(1)]),
        say("I sent the email."),
        say("High at nine."),
    ];
    let (mut rt, world) = limited(script, 3, 50);
    rt.abilities.checkpoints = true;
    ask(&mut rt);
    let (_, _, state) = world.kept.borrow().last().unwrap().clone();
    assert_eq!(state["progress"]["state"]["over"], true);
    let (mut rt, world) = limited(vec![say("High at nine.")], 3, 50);
    rt.abilities.checkpoints = true;
    assert_eq!(again(&mut rt, state).unwrap(), "High at nine.");
    let asked = world.asked.borrow()[0].clone();
    assert!(asked["tools"].is_null());
    assert!(asked["messages"].to_string().contains("the last step"));

    // The second call was refused before the third one was cut off.
    let write = |n: usize| {
        (
            "write_file",
            json!({"path":format!("{n}.md"),"content":"One"}),
        )
    };
    let script = vec![calls(&[read(1), write(2)]), say("Done.")];
    let (mut rt, world) = limited(script, 9, 1);
    rt.abilities.checkpoints = true;
    ask(&mut rt);
    let kept = world.kept.take().into_iter().map(|(_, _, state)| state);
    let state = kept
        .into_iter()
        .find(|state| state["progress"]["running"].is_string())
        .unwrap();
    let mut state = state;
    // As it stands once that refusal is counted.
    state["progress"]["calls"] = json!(2);
    let (mut rt, world) = limited(vec![say("High at nine.")], 9, 1);
    rt.abilities.checkpoints = true;
    again(&mut rt, state).unwrap();
    assert!(world.asked.borrow()[0]["tools"].is_null());
}

#[test]
fn a_written_part_is_never_given_up_for_a_look_up() {
    let mut part = say("The high tide today is at 09:15, ");
    part["choices"][0]["finish_reason"] = json!("length");
    let (mut rt, world) = chat(vec![part]);
    for _ in 0..2 {
        let error = anyhow::anyhow!("The line dropped");
        rt.host.script.borrow_mut().push_back(Err(ModelError {
            passing: None,
            busy: false,
            error,
        }));
    }
    let said = ask(&mut rt);
    assert!(
        said.starts_with("The high tide today is at 09:15,"),
        "{said}"
    );
    assert!(!world.saved.borrow().is_empty());
}
