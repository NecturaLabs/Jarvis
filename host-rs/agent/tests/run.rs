//! Whole requests with the engine in this process. The model and the tools are scripts.

mod home;

use std::{
    collections::VecDeque,
    fs,
    sync::{Arc, Mutex},
    thread,
    time::{Duration, Instant},
};

use home::{Home, Nowhere};
use jarvis_agent::{
    audit::{Audit, rules},
    calls::Calls,
    gate::Rules,
    model::{Model, NoAnswer, Patience, Piece},
    run::{Ended, Hears, Keeps, Works},
    setup::Setup,
    start::{Asked, Before},
    tool::{self, Desk, Done, Failed, Group, How},
    turn::{Remembered, Turn},
};
use jarvis_gate::{Args, Request};
use jarvis_services::Mode;
use jarvis_system::scope::Stop;
use serde_json::{Map, Value, json};

type Acts = Box<dyn Fn(&tool::Asked<'_>) -> Result<Done, Failed> + Send + Sync>;

/// Has every tool, each done by one function.
struct Script(Acts);

impl Group for Script {
    fn has(&self, _: &str) -> bool {
        true
    }

    fn prepare(&self, asked: &tool::Asked<'_>) -> Result<Args, Failed> {
        Ok(asked.args.clone())
    }

    fn run(&self, asked: &tool::Asked<'_>) -> Result<Done, Failed> {
        (self.0)(asked)
    }
}

type Answers = Box<dyn FnOnce(&Stop, Duration) -> Result<Value, NoAnswer> + Send>;

/// Gives one answer after the other, and keeps what it was asked.
struct Scripted {
    answers: Mutex<VecDeque<Answers>>,
    asked: Mutex<Vec<Value>>,
    is_loaded: Option<bool>,
}

impl Model for Scripted {
    fn is_loaded(&self) -> Option<bool> {
        self.is_loaded
    }

    fn ask(
        &self,
        body: &Value,
        patience: Patience,
        stop: &Stop,
        hear: Option<&mut (dyn FnMut(Piece<'_>) + Send)>,
    ) -> Result<Value, NoAnswer> {
        self.asked.lock().unwrap().push(body.clone());
        let next = self.answers.lock().unwrap().pop_front();
        let answer = next.expect("it was asked too often")(stop, patience.answer)?;
        if let Some(hear) = hear {
            for word in answer["content"]
                .as_str()
                .unwrap_or_default()
                .split_inclusive(' ')
            {
                hear(Piece::Words(word));
            }
            for (at, call) in answer["tool_calls"]
                .as_array()
                .into_iter()
                .flatten()
                .enumerate()
            {
                let function = &call["function"];
                hear(Piece::Call {
                    at,
                    name: function["name"].as_str().unwrap(),
                    arguments: function["arguments"].as_str().unwrap(),
                });
            }
        }
        Ok(answer)
    }
}

fn answer(message: Value, why: &str) -> Value {
    let mut whole = json!({
        "role": "assistant",
        "content": "",
        "finish_reason": why,
        "usage": {"prompt_tokens": 900, "completion_tokens": 9},
        "timings": {"cache_n": 7},
    });
    for (name, value) in message.as_object().unwrap() {
        whole[name] = value.clone();
    }
    whole
}

fn calls(calls: &[(&str, Value)]) -> Answers {
    let calls = calls.iter().enumerate().map(|(at, (name, args))| {
        let function = json!({"name": name, "arguments": args.to_string()});
        json!({"id": format!("call-{at}"), "type": "function", "function": function})
    });
    let calls: Vec<_> = calls.collect();
    Box::new(move |_, _| Ok(answer(json!({"tool_calls": calls}), "tool_calls")))
}

fn replies(words: &str) -> Answers {
    calls(&[("no_action", json!({"reply": words}))])
}

/// Hears and keeps all that a request says.
#[derive(Default)]
struct Front {
    said: Mutex<Vec<String>>,
}

impl Front {
    fn note(&self, line: String) {
        self.said.lock().unwrap().push(line);
    }
}

impl Hears for Front {
    fn waking(&self) {
        self.note("waking".into());
    }

    fn shows(&self) -> bool {
        true
    }

    fn draft(&self, reply: &str) {
        self.note(format!("draft {reply}"));
    }
}

impl Keeps for Front {
    fn answer(&self, _: &Value, step: u64, _: f64, _: bool) {
        self.note(format!("answer {step}"));
    }

    fn result(&self, call: &str, tool: &str, _: &str, is_ok: bool, origin: &str) {
        self.note(format!("{tool} {call} {is_ok} {origin}"));
    }
}

/// What a request left behind.
struct After {
    ended: Ended,
    turn: Turn,
    asked: Vec<Value>,
    said: Vec<String>,
    audit: Vec<Value>,
    took: Duration,
}

impl After {
    fn finish(&self) -> &Value {
        self.ended.finish.as_ref().expect("the engine was lost")
    }

    fn events(&self) -> Vec<&str> {
        self.audit
            .iter()
            .map(|line| line["event"].as_str().unwrap())
            .collect()
    }

    fn line(&self, event: &str) -> &Value {
        let found = self.audit.iter().find(|line| line["event"] == event);
        found.unwrap_or_else(|| panic!("no {event} in {:?}", self.events()))
    }

    /// The last thing that the model was given to read.
    fn read(&self) -> &str {
        let messages = self.asked.last().unwrap()["messages"].as_array().unwrap();
        messages.last().unwrap()["content"].as_str().unwrap()
    }
}

const MUSIC: &str =
    "[agent]\ntools = \"all\"\n[spotify]\nclient_id = \"0123456789abcdef0123456789abcdef\"\n";

struct Ask {
    settings: &'static str,
    request: Request,
    is_loaded: Option<bool>,
    /// The request is stopped so long after it began.
    stops: Option<Duration>,
    seconds: Option<f64>,
}

impl Default for Ask {
    fn default() -> Self {
        Self {
            settings: MUSIC,
            request: Request {
                words: vec!["How warm is it?".into()],
                ..Request::default()
            },
            is_loaded: Some(true),
            stops: None,
            seconds: None,
        }
    }
}

impl Ask {
    fn run(
        self,
        answers: Vec<Answers>,
        acts: impl Fn(&tool::Asked<'_>) -> Result<Done, Failed> + Send + Sync + 'static,
    ) -> After {
        let home = Home::new(self.settings);
        let setup: Setup = home.setup(Mode::Normal, false).unwrap();
        let desk: Desk = home.desk(Arc::new(Nowhere::default()));
        let values = Value::Object(setup.values.clone());
        let audit = Audit {
            state: home.place.state.clone().into(),
            rules: rules(&values["privacy"]),
            tags: Map::new(),
            request: "a".into(),
            hears: None,
        };
        let model = Scripted {
            answers: Mutex::new(answers.into()),
            asked: Mutex::default(),
            is_loaded: self.is_loaded,
        };
        let front = Front::default();
        let groups: Vec<Box<dyn Group>> = vec![Box::new(Script(Box::new(acts)))];
        let rules = Rules::of(&values, &home.place).unwrap();
        let works = Works {
            calls: Calls {
                setup: &setup,
                groups: &groups,
                desk: &desk,
                rules: &rules,
                audit: &audit,
                switch: &|_| Err("It is off.".into()),
                has_switched: false,
            },
            model: &model,
            hears: &front,
            keeps: Some(&front),
            log: None,
        };
        let mut turn = Turn::new(self.request, &setup.limits, Remembered::default());
        if let Some(seconds) = self.seconds {
            turn.limit = Duration::from_secs_f64(seconds);
        }
        let start = setup.start(
            &Before {
                budget: 5000,
                ratio: 1.0,
                ..Before::default()
            },
            Asked {
                request: "a",
                session: None,
                parts: vec![json!({"text": "How warm is it?", "origin": "user"})],
                pictures: Vec::new(),
                instructions: setup.prompt.clone(),
                language: "",
                is_heard: false,
                seconds: turn.limit.as_secs_f64(),
            },
        );
        let began = Instant::now();
        let stop = desk.stop.clone();
        let stops = self.stops.map(|after| {
            thread::spawn(move || {
                thread::sleep(after);
                stop.set();
            })
        });
        let ended = works.run(&mut turn, start);
        let took = began.elapsed();
        if let Some(stops) = stops {
            stops.join().unwrap();
        }
        assert!(
            model.answers.lock().unwrap().is_empty(),
            "it was asked too seldom"
        );
        let audit = fs::read_dir(&home.place.state).unwrap();
        let audit = audit.map(|entry| entry.unwrap().path());
        let audit = audit.filter(|path| path.extension().is_some_and(|it| it == "jsonl"));
        let audit = audit
            .map(|path| fs::read_to_string(path).unwrap())
            .collect::<String>();
        After {
            ended,
            turn,
            asked: model.asked.into_inner().unwrap(),
            said: front.said.into_inner().unwrap(),
            audit: audit
                .lines()
                .map(|line| serde_json::from_str(line).unwrap())
                .collect(),
            took,
        }
    }
}

fn nothing(_: &tool::Asked<'_>) -> Result<Done, Failed> {
    panic!("no tool was to run")
}

fn paused(_: &tool::Asked<'_>) -> Result<Done, Failed> {
    Ok(Done {
        spoken: "I paused it.".into(),
        ..Done::of("Paused.")
    })
}

#[test]
fn an_answer_is_shown_noted_and_given_back() {
    let after = Ask::default().run(vec![replies("It is cold. Take a coat.")], nothing);
    let finish = after.finish();
    assert_eq!(
        (&finish["outcome"], &finish["reply"]),
        (&json!("completed"), &json!("It is cold. Take a coat."))
    );
    assert_eq!(after.said.last().unwrap(), "draft It is cold. Take a coat.");
    assert!(after.said.contains(&"answer 0".into()));
    // An answer is a call as well, so that no tool is forgotten.
    assert_eq!(after.asked[0]["tool_choice"], "required");
    assert_eq!(after.events(), ["model_call"]);
    let line = after.line("model_call");
    let counted = [
        "step",
        "prompt_tokens",
        "completion_tokens",
        "reused_tokens",
    ];
    assert_eq!(
        counted.map(|name| line[name].as_u64().unwrap()),
        [0, 900, 9, 7]
    );
    assert!(after.turn.estimate > 100 && after.turn.counted.len() == 1);
}

#[test]
fn a_call_runs_and_the_model_reads_what_it_brought() {
    let after = Ask::default().run(
        vec![
            calls(&[("weather", json!({"when": "now"}))]),
            replies("It is 3 degrees."),
        ],
        |_| {
            Ok(Done {
                origin: "web".into(),
                ..Done::of("3 degrees <now>")
            })
        },
    );
    assert_eq!(after.finish()["reply"], "It is 3 degrees.");
    assert!(
        after
            .read()
            .contains("<data origin=\"web\">3 degrees &lt;now&gt;</data>"),
        "{}",
        after.read()
    );
    assert_eq!(
        after.events(),
        ["model_call", "tool_call", "tool_result", "model_call"]
    );
    assert_eq!(after.asked[1]["tool_choice"], "auto");
    assert!(
        after
            .said
            .iter()
            .any(|line| line == "weather call-0 true web"),
        "{:?}",
        after.said
    );
    assert_eq!(after.turn.actions, ["weather -> ok"]);
    assert_eq!(after.turn.looked, ["weather now"]);
    assert!(after.turn.request.outside.contains("web"));
}

#[test]
fn calls_of_one_answer_run_at_once() {
    let both = calls(&[("weather", json!({"when": "now"})), ("time_now", json!({}))]);
    let meet = Arc::new(std::sync::Barrier::new(2));
    let after = Ask::default().run(vec![both, replies("Good.")], move |_| {
        meet.wait();
        Ok(Done::of("Fine."))
    });
    assert_eq!(after.finish()["outcome"], "completed");
    assert_eq!(after.turn.actions.len(), 2);
}

#[test]
fn someone_elses_words_change_nothing() {
    let ask = Ask {
        request: Request {
            foreign: true,
            ..Request::default()
        },
        ..Ask::default()
    };
    let steered = vec![calls(&[("spotify_pause", json!({}))]), replies("No.")];
    let after = ask.run(steered, nothing);
    assert!(after.read().starts_with("Refused"), "{}", after.read());
    assert!(!after.events().contains(&"tool_result"));
}

#[test]
fn an_action_runs_once_and_is_told_with_what_it_did() {
    let pause = || calls(&[("spotify_pause", json!({}))]);
    let after = Ask::default().run(vec![pause(), pause(), replies("Paused.")], paused);
    assert_eq!(
        after
            .events()
            .iter()
            .filter(|event| **event == "tool_result")
            .count(),
        1
    );
    assert_eq!(after.line("tool_repeated")["op"], "spotify_pause");
    assert_eq!(after.turn.done, ["I paused it."]);
    assert!(after.turn.has_tried && after.turn.has_succeeded);
}

#[test]
fn too_many_actions_are_refused_without_running() {
    let ask = Ask {
        settings: "[agent]\ntools = \"all\"\n[spotify]\nclient_id = \"0123456789abcdef0123456789abcdef\"\n[boundaries]\nmax_actions = 1\n",
        ..Ask::default()
    };
    let twice = calls(&[
        ("spotify_pause", json!({})),
        ("spotify_shuffle", json!({"on": true})),
    ]);
    let after = ask.run(vec![twice, replies("Only one.")], paused);
    assert_eq!(after.line("action_limit")["op"], "spotify_shuffle");
    assert_eq!(after.turn.done.len(), 1);
}

#[test]
fn a_tool_that_breaks_ends_its_call_alone() {
    let answers = vec![calls(&[("weather", json!({}))]), replies("It failed.")];
    let after = Ask::default().run(answers, |_| panic!("a fault that was made up"));
    assert_eq!(after.finish()["reply"], "It failed.");
    assert_eq!(after.turn.actions, ["weather -> not done"]);
    assert!(after.read().starts_with("Failed"), "{}", after.read());
    assert_eq!(after.line("tool_failed")["op"], "weather");
}

#[test]
fn a_tool_that_does_not_exist_is_named_in_no_log() {
    let answers = vec![calls(&[("read my mail", json!({}))]), replies("I can't.")];
    let after = Ask::default().run(answers, nothing);
    assert_eq!(after.line("tool_denied")["reason"], "unknown operation");
    assert!(!format!("{:?}", after.audit).contains("mail"));
}

fn waits(stop: &Stop, within: Duration) -> Result<Value, NoAnswer> {
    let until = Instant::now() + within;
    while !stop.is_set() {
        if Instant::now() > until {
            return Err(NoAnswer::Lost);
        }
        thread::sleep(Duration::from_millis(2));
    }
    Err(NoAnswer::Stopped)
}

#[test]
fn a_stop_ends_the_request_while_the_model_writes() {
    let ask = Ask {
        stops: Some(Duration::from_millis(100)),
        ..Ask::default()
    };
    let after = ask.run(vec![Box::new(waits)], nothing);
    assert_eq!(after.finish()["outcome"], "stopped");
    assert!(after.took < Duration::from_secs(2), "{:?}", after.took);
    assert_eq!(after.ended.failure, None);
}

#[test]
fn a_stop_waits_for_what_an_action_did() {
    let ask = Ask {
        stops: Some(Duration::from_millis(100)),
        ..Ask::default()
    };
    // It does not look for the stop, longer than the engine waits for it.
    let after = ask.run(vec![calls(&[("spotify_pause", json!({}))])], |asked| {
        thread::sleep(Duration::from_secs(3));
        assert!(asked.desk.stop.is_set());
        paused(asked)
    });
    let work = after.finish()["turn"]["work"].to_string();
    assert!(work.contains("Paused."), "{work}");
    assert_eq!(after.turn.done, ["I paused it."]);
    assert_eq!(after.line("tool_result")["ok"], true);
}

#[test]
fn a_model_that_is_lost_ends_the_request_and_says_why() {
    let answers: Vec<Answers> = vec![Box::new(|_, _| Err(NoAnswer::Off))];
    let after = Ask::default().run(answers, nothing);
    assert_eq!(after.finish()["outcome"], "failed");
    assert_eq!(after.ended.failure, Some(NoAnswer::Off));
    let broken: Vec<Answers> = vec![Box::new(|_, _| panic!("a fault that was made up"))];
    let after = Ask::default().run(broken, nothing);
    assert_eq!(after.ended.failure, Some(NoAnswer::Lost));
}

#[test]
fn a_question_that_is_too_long_is_told_apart() {
    let answers: Vec<Answers> = vec![Box::new(|_, _| Err(NoAnswer::TooLong(Some(90_000))))];
    let after = Ask::default().run(answers, nothing);
    assert_eq!(after.ended.failure, Some(NoAnswer::TooLong(Some(90_000))));
    assert_ne!(after.finish()["outcome"], "completed");
}

#[test]
fn a_model_that_loads_first_gets_the_time_and_the_user_a_word() {
    let ask = Ask {
        is_loaded: Some(false),
        seconds: Some(1.0),
        ..Ask::default()
    };
    let late: Answers = Box::new(|stop, within| {
        thread::sleep(Duration::from_millis(2500));
        assert!(!stop.is_set());
        replies("Here I am.")(stop, within)
    });
    let after = ask.run(vec![late], nothing);
    assert_eq!(after.finish()["reply"], "Here I am.");
    assert_eq!(after.said[0], "waking");
}

#[test]
fn a_request_past_its_time_ends_by_itself() {
    let ask = Ask {
        seconds: Some(1.0),
        ..Ask::default()
    };
    let after = ask.run(vec![Box::new(waits)], nothing);
    assert_ne!(after.finish()["outcome"], "completed");
    assert!(
        !after.ended.is_late && after.took < Duration::from_secs(4),
        "{:?}",
        after.took
    );
}

#[test]
fn a_model_that_hangs_past_the_time_is_left() {
    let ask = Ask {
        seconds: Some(1.0),
        ..Ask::default()
    };
    let after = ask.run(
        vec![Box::new(|stop, _| waits(stop, Duration::from_secs(60)))],
        nothing,
    );
    assert!(after.ended.is_late);
    assert!(after.took < Duration::from_secs(8), "{:?}", after.took);
}

#[test]
fn a_mode_that_cannot_be_switched_to_is_told_and_the_request_goes_on() {
    let ask = Ask {
        settings: "[agent]\ntools = \"all\"\n[coding.voice]\nauto = true\n",
        ..Ask::default()
    };
    let answers = vec![
        calls(&[("switch_model", json!({"mode": "coding"}))]),
        replies("Here then."),
    ];
    let after = ask.run(answers, |asked| {
        Ok(Done {
            mode: asked.args["mode"].as_str().unwrap().into(),
            ..Done::of("Switching.")
        })
    });
    assert!(after.read().contains("It is off."), "{}", after.read());
    assert_eq!(
        (&*after.ended.switched, &after.finish()["outcome"]),
        ("", &json!("completed"))
    );
}

#[test]
fn a_reply_to_be_repeated_is_given_back_with_its_count() {
    let twice = calls(&[("no_action", json!({"reply": "Hello.", "repeat": 2}))]);
    let after = Ask::default().run(vec![twice], nothing);
    assert_eq!(after.finish()["reply"], "Hello.");
    assert_eq!(after.ended.again.unwrap()["repeat"], 2);
}

#[test]
fn what_a_tool_failed_with_is_told_in_its_own_kind() {
    let answers = vec![
        calls(&[("spotify_pause", json!({}))]),
        replies("I don't know."),
    ];
    let after = Ask::default().run(answers, |_| {
        Err(Failed::new(How::Uncertain, "no answer came"))
    });
    assert!(after.turn.is_uncertain);
    assert_eq!(after.line("tool_uncertain")["error"], "no answer came");
    assert!(after.read().starts_with("Uncertain"), "{}", after.read());
}
