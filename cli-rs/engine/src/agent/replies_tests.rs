//! An answer that the length limit cuts, part by part.
use super::{
    fake::{calls, chat, person, say},
    *,
};

const END: &str = "\n\nThat is as far as one reply goes. Ask me to go on.";

fn cut(text: &str) -> Value {
    let mut reply = say(text);
    reply["choices"][0]["finish_reason"] = json!("length");
    reply
}
fn answer(answers: Vec<Value>, change: impl FnOnce(&mut Runtime<fake::Fake>)) -> String {
    let (mut rt, _) = chat(answers);
    change(&mut rt);
    rt.turn("Tell me", &AtomicBool::new(false), &mut person(|_| "once"))
        .unwrap()
}

#[test]
fn a_part_that_begins_before_the_cut_is_joined_without_the_repeat() {
    assert_eq!(joined("", "One"), "One");
    assert_eq!(
        joined("High at nine", "at nine and ten"),
        "High at nine and ten"
    );
    assert_eq!(joined("Straße über", "ße über Köln"), "Straße über Köln");
    // Five letters can be chance.
    assert_eq!(joined("one two", "e two"), "one twoe two");
    let draft = |earlier: &str, part: &str| {
        let guard = claims::Guard::default();
        Draft::new(&guard, earlier).add(part, Duration::from_secs(1))
    };
    assert_eq!(
        draft("High at nine", "at nine.").unwrap().1,
        "High at nine."
    );
}

#[test]
fn an_answer_that_says_the_same_over_and_over_stops_going_on() {
    for text in [
        "",
        "No, no, no, no.",
        "| a | b |\n|---|---|---|---|---|---|---|---|---|---|",
    ] {
        assert_eq!(looped_at(text), None, "{text}");
    }
    let line = "And the tide comes in. ";
    assert_eq!(looped_at(&format!("Well. {}", line.repeat(4))), None);
    let text = format!("Well. {}And the ti", line.repeat(9));
    let kept = &text[..looped_at(&text).unwrap()];
    assert_eq!(kept.matches("comes in").count(), 4, "{kept}");
    // Only its end counts.
    assert_eq!(
        looped_at(&format!("{}Then it went out again.", line.repeat(9))),
        None
    );
    let said = answer(vec![cut(&text), say("never asked for")], |_| {});
    assert!(said.ends_with(END) && !said.contains("never"), "{said}");
}

#[test]
fn what_was_written_stays_when_the_rest_cannot_come() {
    let call = calls(&[("run_command", json!({"command":"ls"}))]);
    // A call instead of the rest, though no tool was offered.
    assert_eq!(
        answer(vec![cut("One two"), call], |_| {}),
        format!("One two{END}")
    );
    // The line drops, or the server refuses.
    let said = answer(vec![cut("One two")], |rt| {
        let error = anyhow::anyhow!("The daily limit is used up");
        let error = ModelError {
            passing: None,
            busy: false,
            error,
        };
        rt.host.script.borrow_mut().push_back(Err(error));
    });
    assert_eq!(said, format!("One two{END}"));
    // The answer itself fills the window.
    let long: String = (0..20000).map(|n| format!("{n} ")).collect();
    let said = answer(vec![cut(&long), say("never asked for")], |rt| {
        rt.context = 32768
    });
    assert_eq!(said, format!("{}{END}", long.trim_end()));
}

#[test]
fn going_on_takes_no_step_of_the_work() {
    let parts = (0..6).map(|n| cut(&format!("Part {n}. ")));
    let said = answer(parts.chain([say("End.")]).collect(), |rt| {
        rt.abilities.unlimited = false;
        rt.host.settings.max_steps = 2;
    });
    assert_eq!(said, "Part 0. Part 1. Part 2. Part 3. Part 4. Part 5. End.");
}
