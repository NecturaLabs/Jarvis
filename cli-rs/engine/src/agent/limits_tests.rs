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
fn a_thorough_look_gets_time_steps_and_calls_on_top() {
    let limits = steps::Limits {
        unlimited: false,
        time: Some(Duration::from_secs(60)),
        steps: 2,
        calls: 3,
        lookups: 0,
    };
    assert!(limits.last(1));
    let mut all = steps::More::default();
    for more in [
        json!({"seconds":30,"steps":5,"calls":5}),
        json!({"seconds":-1}),
    ] {
        all.allow(&more);
        // Kept with the request, so a restart takes nothing of it away.
        all = serde_json::from_value(serde_json::to_value(all).unwrap()).unwrap();
        let limits = limits.with(&all);
        assert_eq!(limits.time, Some(Duration::from_secs(90)));
        assert_eq!((limits.steps, limits.calls), (7, 8));
        assert!(!limits.last(1) && limits.last(6));
    }
}

#[test]
fn a_part_of_a_song_gives_back_no_more_than_a_minute() {
    let limits = steps::Limits {
        unlimited: false,
        time: Some(Duration::from_secs(90)),
        steps: 2,
        calls: 3,
        lookups: 0,
    };
    for (took, time) in [(10, 100), (60, 150), (151, 150)] {
        let mut more = steps::More::default();
        more.sound(Duration::from_secs(took));
        let limits = limits.with(&more);
        assert_eq!(limits.time, Some(Duration::from_secs(time)), "{took}");
        assert_eq!((limits.steps, limits.calls), (3, 4));
    }
}

#[test]
fn answers_that_bring_nothing_new_end_the_request_only_where_that_is_set() {
    let failing = |n: usize| calls(&[("run_command", json!({"command":format!("make t{n}")}))]);
    for (most, asked) in [(Some(4), 5), (None, 7)] {
        let mut script: Vec<_> = (0..6).map(failing).collect();
        script.push(say("Nothing is there."));
        if most.is_some() {
            script[4] = say("Nothing is there.");
        }
        let (mut rt, world) = limited(script, 50, 50);
        rt.host.settings.idle_answers = most;
        rt.host.runs = Box::new(
            |_, _, _| json!({"ok":false,"text":"exit 2","started":true,"reason":"failed","exit_code":2}),
        );
        assert_eq!(ask(&mut rt), "Nothing is there.");
        assert_eq!(world.asked.borrow().len(), asked);
        let told = world.asked.borrow().last().unwrap().to_string();
        assert_eq!(
            told.contains("last 4 model calls made nothing new"),
            most.is_some()
        );
    }
}

#[test]
fn calls_that_only_take_turns_are_no_progress() {
    let turns = ["git status", "ls"]; // each may be run again once the other has run
    let run = |n: usize| calls(&[("run_command", json!({"command":turns[n % 2]}))]);
    let quiet = calls(&[("no_action", json!({"reply":"Hm."})), read(9)]);
    let mut script: Vec<_> = (0..6).map(run).collect();
    script.push(quiet);
    let (mut rt, world) = limited(script, 50, 50);
    rt.host.settings.idle_answers = Some(4);
    let said = ask(&mut rt);
    assert!(
        said.starts_with("I stopped because my last steps made nothing new."),
        "{said}"
    );
    assert_eq!(world.asked.borrow().len(), 7);
    assert!(
        world.asked.borrow()[6]
            .to_string()
            .contains("last 4 model calls made nothing new")
    );
}

#[test]
fn a_command_tells_no_more_than_a_result_may() {
    let run = calls(&[("run_command", json!({"command":"cat tides"}))]);
    for (room, most) in [(3000, 3200), (20_000, COMMAND_CHARS + 200)] {
        let (mut rt, world) = limited(vec![run.clone(), say("Read it.")], 50, 50);
        rt.host.settings.result_chars = room;
        rt.host.runs = Box::new(|_, _, _| {
            let text = "tide ".repeat(4000);
            json!({"ok":true,"text":text,"model_text":text,"started":true})
        });
        ask(&mut rt);
        let asked = world.asked.borrow();
        let told = asked[1]["messages"].as_array().unwrap().last().unwrap()["content"]
            .as_str()
            .unwrap()
            .chars()
            .count();
        assert!((most - 300..most).contains(&told), "{told}");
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
    fn steer(&mut self) -> Vec<Steer> {
        if self.2 || self.1.asked.borrow().len() < 2 {
            return vec![];
        }
        self.2 = true;
        vec!["In feet".to_owned().into()]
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
        overheard: None,
        submission: Submission::default(),
        ran: None,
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
            steered: false,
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

#[test]
fn a_step_and_a_call_limit_reached_together_are_answered() {
    let both = calls(&[read(1), read(2)]);
    let (mut rt, _) = limited(vec![both.clone(), say("High at nine.")], 1, 1);
    assert_eq!(ask(&mut rt), "High at nine.");
    // A guess takes a step and leaves nothing behind.
    let script = vec![say("It is 21 °C."), both, say("High at nine.")];
    let (mut rt, _) = limited(script, 2, 1);
    assert_eq!(ask(&mut rt), "High at nine.");
}

fn define(rt: &mut Runtime<Fake>, name: &str, origin: &str) {
    let schema = crate::tools::lookup(name).unwrap()["schema"].clone();
    let definition = json!({"schema":schema,"group":"core","effect":true,"origin":origin});
    let definition = serde_json::from_value(definition).unwrap();
    rt.given = Given::new(vec![(name.into(), definition)]).unwrap();
}

#[test]
fn the_tests_of_a_defined_command_count() {
    let run = calls(&[("run_command", json!({"command":"pytest"}))]);
    let (mut rt, _) = chat(vec![run, say("All tests passed.")]);
    define(&mut rt, "run_command", "shell");
    rt.host.runs = Box::new(|_, _, _| {
        json!({"ok":true,"text":"3 passed","started":true,"exit_code":0,
            "test_tail":"3 passed in 0.1s"})
    });
    assert_eq!(ask(&mut rt), "All tests passed.");
    assert_eq!(rt.proof["tested"], true);
}

#[test]
fn code_is_sent_to_a_linter_only_where_the_project_has_one() {
    for (able, has) in [(true, true), (true, false), (false, true)] {
        let write = json!({"path":"price.py","mode":"create","content":"total = 3\n"});
        let written = calls(&[("write_file", write)]);
        let (mut rt, world) = chat(vec![written, say("Saved."), say("Saved, not linted.")]);
        define(&mut rt, "write_file", "file");
        rt.abilities.lints = able;
        world.no_linter.store(!has, Ordering::Release);
        ask(&mut rt);
        let asked = json!(world.asked.borrow().last()).to_string();
        assert_eq!(
            asked.contains("no linter has passed on it"),
            able && has,
            "{asked}"
        );
    }
}

/// Adds these words at the first step.
struct Quote(Option<String>);
impl Interaction for Quote {
    fn emit(&mut self, _: Value) {}
    fn approve(&mut self, _: Value) -> String {
        "once".into()
    }
    fn steer(&mut self) -> Vec<Steer> {
        self.0.take().map(Steer::from).into_iter().collect()
    }
}

#[test]
fn the_user_can_quote_a_note_of_the_engine() {
    let words = format!("What does this mean: {}", notes::list("- [ ] Dig"));
    let (mut rt, world) = chat(vec![say("High at nine.")]);
    rt.abilities.checkpoints = true;
    let mut ui = Quote(Some(words));
    rt.turn("Read it", &AtomicBool::new(false), &mut ui)
        .unwrap();
    let (_, _, state) = world.kept.borrow().last().unwrap().clone();
    let kept = state["progress"]["messages"].to_string();
    assert!(kept.contains("- [ ] Dig"), "{kept}");
}

#[test]
fn the_next_request_knows_which_search_was_stopped() {
    let search = calls(&[("search_files", json!({"glob":"*atlas*"}))]);
    let (mut rt, world) = chat(vec![calls(&[read(1)]), search, say("It is in the attic.")]);
    let stop = Rc::new(AtomicBool::new(false));
    let pressed = stop.clone();
    rt.host.runs = Box::new(move |_, name, _| {
        pressed.store(name == "search_files", Ordering::Release);
        json!({"ok":true,"text":"Nothing yet.","started":true})
    });
    rt.turn("Find the atlas", &stop, &mut person(|_| "once"))
        .unwrap_err();
    stop.store(false, Ordering::Release);
    ask(&mut rt);
    let asked = json!(world.asked.borrow().last()).to_string();
    assert!(asked.contains("*atlas*"), "{asked}");
    assert!(asked.contains(notes::NO_RESULT), "{asked}");
}

#[test]
fn a_command_may_run_again_until_it_gives_the_same_over_and_over() {
    let run = || calls(&[("run_command", json!({"command":"make test"}))]);
    let write = || calls(&[("write_file", json!({"path":"a","content":"b"}))]);
    let end = || say("It still fails.");
    let six = || (0..6).map(|_| run()).chain([end()]).collect::<Vec<_>>();
    let mended = [run(), run(), run(), write()];
    // The fourth is the first that counts as going nowhere, and three in a row end the work.
    for (script, ran) in [(six(), 6), ([mended.to_vec(), six()].concat(), 10)] {
        let (mut rt, world) = chat(script);
        world.repeats.store(true, Ordering::Release);
        rt.host.runs = Box::new(|_, tool, _| {
            let ok = tool == "write_file";
            json!({"ok":ok,"started":true,"text":"One failed.","exit_code":1})
        });
        ask(&mut rt);
        assert_eq!(world.ran.borrow().len(), ran);
        let asked = json!(world.asked.borrow().last()).to_string();
        assert!(asked.contains("supplied no new evidence"), "{asked}");
    }
}
