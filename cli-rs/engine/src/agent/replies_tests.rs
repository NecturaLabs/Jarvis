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
    // A table can have the same row a few times.
    let row = "| Monday | closed | closed | closed |\n";
    assert_eq!(looped_at(&row.repeat(20)), None);
    let text = format!("Well. {}And the ti", line.repeat(60));
    let kept = &text[..looped_at(&text).unwrap()];
    assert_eq!(kept.matches("comes in").count(), 4, "{kept}");
    // Only its end counts.
    assert_eq!(
        looped_at(&format!("{}Then it went out again.", line.repeat(60))),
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
            steered: false,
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
fn a_call_in_place_of_the_rest_keeps_the_words_beside_it() {
    let mut call = calls(&[("run_command", json!({"command":"ls"}))]);
    call["choices"][0]["message"]["content"] = json!(" three.");
    let (mut rt, world) = chat(vec![cut("One two"), call]);
    let said = rt.turn("Tell me", &AtomicBool::new(false), &mut person(|_| "once"));
    assert_eq!(said.unwrap(), format!("One two three.{END}"));
    assert!(world.ran.borrow().is_empty());
}

#[test]
fn every_answer_of_a_request_has_all_its_parts() {
    // The first one is rejected, as nothing was sent.
    let long = |text: &str, end: &str| {
        let parts = (0..10).map(|n| cut(&format!("{text} {n}. ")));
        parts.chain([say(end)]).collect::<Vec<_>>()
    };
    let script = [long("Tide", "I sent the email."), long("Ebb", "End.")].concat();
    let said = answer(script, |_| {});
    assert!(
        said.starts_with("Ebb 0.") && said.ends_with("Ebb 9. End."),
        "{said}"
    );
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

/// The note is never part of a quote, a list or a block of code that the cut left open.
#[test]
fn the_note_on_a_cut_answer_stands_apart_from_what_was_cut() {
    for (text, closes) in [
        ("> One\n> two", ""),
        ("- an item\n- another", ""),
        ("```\nlet a = 1;", "\n```"),
        ("Two:\n```rust\na\n```\nand\n  ~~~~\n```\nb", "\n~~~~"),
        ("````\n```\nb\n```", "\n````"),
        ("```\na\n````  \nIt is `b", ""),
        // Only a line of marks alone closes a block.
        ("```\nWrite:\n```rust\na", "\n```"),
    ] {
        let said = answer(vec![cut(text), cut("")], |_| {});
        assert_eq!(said, format!("{text}{closes}{END}"));
    }
}

/// A model can go on with the same words until the limit. No more copies are kept than said.
#[test]
fn an_answer_that_loops_is_said_and_kept_four_times_at_most() {
    let row = "It might rain later. ";
    let group = "Let me check the calendar. I see a meeting at noon. ";
    let line = |words: &str| {
        words
            .split_inclusive(". ")
            .last()
            .unwrap()
            .trim()
            .to_owned()
    };
    for (words, rest) in [(row, "It mi"), (group, "Let me")] {
        let text = format!("The weather is mild. {}{rest}", words.repeat(9));
        let mut call = calls(&[("no_action", json!({"reply":text}))]);
        call["choices"][0]["finish_reason"] = json!("length");
        // The arguments of a call end with the limit as well.
        let part = json!({"reply":text}).to_string().replace("\"}", "");
        call["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = json!(part);
        for answer in [cut(&text), call] {
            let (mut rt, _) = chat(vec![answer]);
            rt.abilities.speaks = true;
            let mut said = Vec::new();
            let mut person = Hears(&mut said);
            let reply = rt
                .turn("Tell me", &AtomicBool::new(false), &mut person)
                .unwrap();
            assert!(
                reply.starts_with("The weather is mild. ") && reply.ends_with(END),
                "{reply}"
            );
            assert_eq!(reply.matches(&line(words)).count(), 4, "{reply}");
            let said = said.join(" ");
            assert_eq!(said.matches(&line(words)).count(), 4, "{said}");
        }
    }
}

#[test]
fn a_reading_that_nobody_looked_up_names_the_tool_that_tells_it() {
    let asked = json!([{"role":"user","content":"Remind me: lunch is at 1:30 PM"}]);
    for (reply, tool) in [
        ("It's 16:20 there.", Some("time_now")),
        ("It's 4.20 p.m. there.", Some("time_now")),
        ("Cloudy, 7°C.", Some("weather")),
        ("-3.5 ° and snow.", Some("weather")),
        ("The ratio is 16:9 and the score was 3-2.", None),
        ("Version 4.20 is out.", None),
        ("Lunch is at 1:30 PM.", None),
    ] {
        assert_eq!(super::replies::guessed(reply, &asked), tool, "{reply}");
    }
    let story = format!("At 4:20 PM the bell rang. {}", "Nobody came. ".repeat(60));
    assert_eq!(super::replies::guessed(&story, &asked), None);
}

/// Keeps what is said aloud.
struct Hears<'a>(&'a mut Vec<String>);

impl Interaction for Hears<'_> {
    fn emit(&mut self, event: Value) {
        if event["type"] == "say" {
            self.0.extend(event["text"].as_str().map(str::to_owned));
        }
    }

    fn approve(&mut self, _: Value) -> String {
        "refuse".into()
    }
}

/// Words that the check of an answer sends back where nobody sees the steps: a true report of work, one of a step that failed,
/// and one of something that no call of this request did.
#[test]
fn an_answer_beside_its_steps_stands_as_the_model_wrote_it() {
    let run = |command: &str| calls(&[("run_command", json!({"command":command}))]);
    for answer in [
        "Fixed. Verified: share(100, 2) gives 50 and share(10, 3) gives 3.",
        "I renamed the key and tested it. The linter is not installed, so nothing was linted.",
        "I called the remember tool yesterday and saved your note.",
        "The first build failed. I fixed the key, and the tests passed.",
    ] {
        let (mut rt, world) = chat(vec![
            run("make"),
            run("make test"),
            say(answer),
            say("Other."),
        ]);
        rt.host.runs = Box::new(|_, _, args| {
            let ok = args["command"] != "make";
            json!({"ok":ok,"text":"Ran.","started":true,"exit_code":i64::from(!ok),"reason":if ok {"ok"} else {"failed"}})
        });
        rt.abilities.shown = true;
        let mut ui = person(|_| "once");
        let said = rt
            .turn("Mend it", &AtomicBool::new(false), &mut ui)
            .unwrap();
        assert_eq!(said, answer);
        assert_eq!(world.asked.borrow().len(), 3, "{answer}");
    }
}

#[test]
fn a_deed_when_nothing_ran_goes_back_once() {
    let claim = "I've saved the word heron for every chat.";
    for (second, wanted) in [
        ("I have not saved it.", "I have not saved it."),
        (claim, claim),
    ] {
        let (mut rt, world) = chat(vec![say(claim), say(second), say("Other.")]);
        rt.abilities.shown = true;
        let mut ui = person(|_| "once");
        let said = rt
            .turn("Remember heron", &AtomicBool::new(false), &mut ui)
            .unwrap();
        assert_eq!(said, wanted);
        assert_eq!(world.asked.borrow().len(), 2);
    }
}

/// The steps cannot show how an action ended that was cut off.
#[test]
fn an_action_with_an_unknown_end_is_not_reported_as_done() {
    let send = calls(&[("run_command", json!({"command":"send the letter"}))]);
    let (mut rt, world) = chat(vec![
        send,
        say("I sent the letter."),
        say("I sent the letter."),
    ]);
    rt.abilities.shown = true;
    rt.host.runs = Box::new(
        |_, _, _| json!({"ok":false,"started":true,"uncertain":true,"reason":"interrupted","text":"Unknown."}),
    );
    let mut ui = person(|_| "once");
    let said = rt
        .turn("Send it", &AtomicBool::new(false), &mut ui)
        .unwrap();
    assert!(
        said.contains("I couldn't confirm whether the action"),
        "{said}"
    );
    assert_eq!(world.asked.borrow().len(), 3);
}

/// Words before the call once passed for the whole answer: the request ended with what was to come.
#[test]
fn a_call_that_was_written_as_text_goes_back_and_is_made() {
    let call = "<tool_call>\n<function=write_file>\n<parameter=path>\nplan.md\n</parameter>\n</function>\n</tool_call>";
    for (first, words) in [
        (format!("I'll write the plan now.\n\n{call}"), true),
        (call.to_owned(), false),
    ] {
        let write = json!({"path":"plan.md","mode":"create","content":"High tide at nine."});
        let (mut rt, world) = chat(vec![
            say(&first),
            calls(&[("write_file", write)]),
            say("The plan is in plan.md."),
        ]);
        rt.abilities.shown = true;
        let said = rt
            .turn(
                "Write the plan",
                &AtomicBool::new(false),
                &mut person(|_| "once"),
            )
            .unwrap();
        assert_eq!(said, "The plan is in plan.md.");
        assert_eq!(world.ran.borrow().len(), 1);
        let asked = world.asked.borrow();
        let told = asked[1]["messages"].as_array().unwrap();
        let note = told.last().unwrap()["content"].as_str().unwrap();
        assert!(note.contains("did not run"), "{note}");
        assert_eq!(
            told[told.len() - 2]["content"] == "I'll write the plan now.",
            words
        );
        // What came of it stays out of the chat.
        assert!(!asked[2]["messages"].to_string().contains("did not run"));
    }
}

#[test]
fn a_call_that_is_shown_as_an_example_is_an_answer() {
    let shown =
        "It looks like this: `<tool_call>`.\n\n```xml\n<tool_call>\n<function=read_file>\n```";
    assert_eq!(answer(vec![say(shown)], |_| {}), shown);
    // Written as text again and again, the words before it are all there is.
    let same = "Look at <tool_call> <function=read_file>";
    let answers = vec![say(same), say(same), say(same), say(same)];
    assert_eq!(answer(answers, |_| {}), "Look at");
}
