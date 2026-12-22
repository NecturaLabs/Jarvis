//! What is said of an answer, however the model's words arrive.
use super::{
    fake::{calls, chat, person, say},
    speech::{Checks, Speech, partial_reply},
    *,
};

#[derive(Default)]
struct Ear(Vec<Value>);
impl Interaction for Ear {
    fn emit(&mut self, event: Value) {
        self.0.push(event);
    }
    fn approve(&mut self, _request: Value) -> String {
        "refuse".into()
    }
}
impl Ear {
    fn said(&self) -> Vec<&str> {
        self.0.iter().filter_map(|e| e["text"].as_str()).collect()
    }
    fn heard(&self, kind: &str) -> usize {
        self.0.iter().filter(|e| e["type"] == kind).count()
    }
}

/// The model writes `text` in parts of `size` characters.
fn write(speech: &mut Speech, text: &str, size: usize, ear: &mut Ear) {
    let guard = claims::Guard::default();
    let checks = Checks {
        guard: &guard,
        earlier: "",
        guesses: None,
        replies: true,
    };
    let chars: Vec<char> = text.chars().collect();
    for part in chars.chunks(size) {
        let part: String = part.iter().collect();
        speech.add(&json!({"content":part}), &checks, ear);
    }
}
fn together(words: &str) -> String {
    words.split_whitespace().collect()
}

#[test]
fn what_is_said_makes_the_answer_in_parts_of_any_size() {
    let answers = [
        "It is five. The tide turns at 3.5 metres. Take a coat.",
        "Sure! Down by the old stone harbour — where the boats lie — the water comes back at nine. Hope that helps!",
        "Dr. Vane wrote:\n1. Boil it.\n2. Wait.\n\nThen eat. Let me know if you need anything else.",
        "Well, okay, the tide [S1] is high [S1, S2]. That is all [S2].",
        "Köln liegt am Rhein. Straße für Straße… und dann? Ja!",
        "Of course.",
        "One",
    ];
    for answer in answers {
        let last = crate::openers::trimmed(answer);
        for size in 1..12 {
            let (mut speech, mut ear) = (Speech::default(), Ear::default());
            speech.begin(false);
            write(&mut speech, answer, size, &mut ear);
            speech.finish(&last, &mut ear);
            let wanted = together(&claims::unlabelled(&last));
            assert_eq!(together(&ear.said().join(" ")), wanted, "{size} {answer:?}");
            assert_eq!(ear.heard("answering"), 1, "{size} {answer:?}");
            assert_eq!(ear.heard("hush"), 0);
        }
    }
}

#[test]
fn an_answer_that_begins_again_after_a_lost_connection_goes_on_from_what_was_said() {
    let (mut speech, mut ear) = (Speech::default(), Ear::default());
    speech.begin(false);
    write(
        &mut speech,
        "It is five. The tide turns at nine. Ta",
        3,
        &mut ear,
    );
    speech.begin(false);
    write(
        &mut speech,
        "It is five. The tide turns at ten. Take a coat.",
        3,
        &mut ear,
    );
    speech.finish("It is five. The tide turns at ten. Take a coat.", &mut ear);
    let said = [
        "It is five.",
        "The tide turns at nine.",
        "The tide turns at ten.",
        "Take a coat.",
    ];
    assert_eq!(ear.said(), said);
    // Nothing more to say of an answer that ends earlier.
    let (mut speech, mut ear) = (Speech::default(), Ear::default());
    speech.begin(false);
    write(
        &mut speech,
        "It is five. The tide turns at nine. Ta",
        3,
        &mut ear,
    );
    speech.begin(false);
    write(&mut speech, "It is five.", 3, &mut ear);
    speech.finish("It is five.", &mut ear);
    assert_eq!(ear.said(), ["It is five.", "The tide turns at nine."]);
    // Asked to say it again, it does.
    speech.steered();
    speech.begin(false);
    write(&mut speech, "It is five. Yes.", 3, &mut ear);
    speech.finish("It is five. Yes.", &mut ear);
    assert_eq!(ear.said()[2..], ["It is five.", "Yes."]);
}

#[test]
fn another_process_goes_on_from_what_was_said_since_the_checkpoint() {
    let (mut rt, world) = chat(vec![say("Never read.")]);
    rt.abilities.checkpoints = true;
    rt.abilities.speaks = true;
    let go = AtomicBool::new(false);
    rt.turn("Tell me", &go, &mut person(|_| "once")).unwrap();
    let (_, _, state) = world.kept.borrow()[0].clone();
    let answer = "Down by the old stone harbour, the boats lie dry. The tide turns at nine.";
    for (said, rest) in [
        (
            vec![],
            vec!["Down by the old stone harbour, the boats lie dry. The tide turns at nine."],
        ),
        (
            vec!["Down by the old stone harbour,"],
            vec!["the boats lie dry. The tide turns at nine."],
        ),
        (
            vec!["Down by the old stone harbour,", "the boats lie dry."],
            vec!["The tide turns at nine."],
        ),
        (vec![answer], vec![]),
        (vec!["Something else."], vec![answer]),
    ] {
        let (mut rt, world) = chat(vec![say(answer)]);
        rt.abilities.checkpoints = true;
        rt.abilities.speaks = true;
        let asked = Asked {
            input: "Tell me",
            typed: "Tell me",
            references: &[],
            beside: "",
            submission: Submission::default(),
        };
        let since = Since {
            said: said.iter().map(|text| (*text).to_owned()).collect(),
            ..Since::default()
        };
        let mut ear = Ear::default();
        let reply = rt.resume(state.clone(), since, asked, &go, &mut ear);
        assert_eq!(reply.unwrap(), answer);
        let heard: Vec<_> = ear.0.iter().filter(|e| e["type"] == "say").collect();
        let heard: Vec<_> = heard.iter().map(|e| e["text"].as_str().unwrap()).collect();
        assert_eq!(
            together(&heard.join(" ")),
            together(&rest.join(" ")),
            "{said:?}"
        );
        assert_eq!(world.saved.borrow().last().unwrap()["reply"], answer);
    }
}

#[test]
fn a_time_out_of_thin_air_is_not_said() {
    let look = calls(&[("time_now", json!({}))]);
    let (mut rt, _) = chat(vec![
        say("Hello there. It is 5:42 pm. Take care."),
        look,
        say("It is 6:10 pm. Take care."),
    ]);
    rt.abilities.speaks = true;
    rt.host.runs = Box::new(|_, _, _| json!({"ok":true,"text":"6:10 pm"}));
    let mut ear = Ear::default();
    rt.turn("What time is it?", &AtomicBool::new(false), &mut ear)
        .unwrap();
    let said: Vec<_> = ear
        .0
        .iter()
        .filter(|e| e["type"] == "say")
        .map(|e| e["text"].clone())
        .collect();
    assert!(!json!(said).to_string().contains("5:42"), "{said:?}");
    assert_eq!(said, ["Hello there.", "It is 6:10 pm.", "Take care."]);
}

#[test]
fn a_request_without_the_ability_says_nothing() {
    let (mut rt, _) = chat(vec![say("Sure! It is five. Hope that helps!")]);
    let mut ear = Ear::default();
    let answer = rt
        .turn("Tell me", &AtomicBool::new(false), &mut ear)
        .unwrap();
    assert_eq!(answer, "Sure! It is five. Hope that helps!");
    assert_eq!(ear.heard("say") + ear.heard("answering"), 0);
}

#[test]
fn a_reply_in_a_call_is_read_only_as_far_as_it_is_whole() {
    for (arguments, words) in [
        ("", Some("")),
        (r#"{"rep"#, Some("")),
        (r#"{ "reply" : "Hi th"#, Some("Hi th")),
        (r#"{"reply":"a\"#, Some("a")),
        (r#"{"reply":"a\\"#, Some("a\\")),
        (r#"{"reply":"caf\u00"#, Some("caf")),
        (r#"{"reply":"caf\u00e9!"#, Some("café!")),
        (r#"{"reply":"x\ud83d"#, Some("x")),
        (r#"{"reply":"x\ud83d\ude"#, Some("x")),
        (r#"{"reply":"x\ud83d\ude00"#, Some("x😀")),
        (r#"{"reply":"done."}"#, Some("done.")),
        (r#"{"reply":"é\"#, Some("é")),
        (r#"{"other": 1}"#, None),
        ("[1, 2]", None),
    ] {
        assert_eq!(partial_reply(arguments).as_deref(), words, "{arguments}");
    }
}

/// Speaks once over a finished answer.
struct Over(Vec<Steer>, usize);
impl Interaction for Over {
    fn emit(&mut self, _event: Value) {}
    fn approve(&mut self, _request: Value) -> String {
        "once".into()
    }
    fn steer(&mut self) -> Vec<Steer> {
        if self.1 == 1 {
            std::mem::take(&mut self.0)
        } else {
            vec![]
        }
    }
    fn heard_out(&mut self) {
        self.1 += 1;
    }
}

#[test]
fn a_restart_after_words_over_an_answer_keeps_the_words_and_no_quote() {
    let script = || {
        let look = calls(&[("web_read", json!({"url":"https://example.org/a"}))]);
        vec![say("It turns at nine."), look, say("At three.")]
    };
    let speaking = |answers| {
        let (mut rt, world) = chat(answers);
        rt.abilities.checkpoints = true;
        rt.abilities.speaks = true;
        (rt, world)
    };
    let steer = Steer {
        text: "And low tide?".into(),
        heard: "It turns".into(),
    };
    let go = AtomicBool::new(false);
    let (mut rt, world) = speaking(script());
    let answer = rt.turn("High tide?", &go, &mut Over(vec![steer], 0));
    assert_eq!(answer.unwrap(), "At three.");
    let read = world.asked.borrow()[1].to_string();
    assert!(read.contains("nothing after it: It turns"), "{read}");
    assert_eq!(
        world.saved.borrow().last().unwrap()["request"],
        "High tide?\nAnd low tide?"
    );
    let kept = world.kept.take();
    let mut later = 0;
    for (_, _, state) in kept {
        let work = state["progress"]["messages"].to_string();
        assert!(!work.contains("It turns"), "{work}");
        if !work.contains("And low tide?") {
            continue;
        }
        later += 1;
        let (mut rt, world) = speaking(vec![say("At three.")]);
        let asked = Asked {
            input: "High tide?",
            typed: "High tide?",
            references: &[],
            beside: "",
            submission: Submission::default(),
        };
        let since = Since {
            steers: vec!["And low tide?".into()],
            ..Since::default()
        };
        let answer = rt.resume(state, since, asked, &go, &mut Ear::default());
        assert_eq!(answer.unwrap(), "At three.");
        let read = world.asked.borrow()[0].to_string();
        assert!(read.contains("Part of what you said was heard"), "{read}");
    }
    assert!(later > 0);
}
