//! What time does to a request and to a conversation: a silence, a request that takes too long, a new day.

mod home;
mod script;
mod spoken;

use std::{
    fs,
    path::Path,
    sync::{
        Arc, Mutex,
        atomic::{AtomicUsize, Ordering},
        mpsc::channel,
    },
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use home::Home;
use jarvis_agent::{
    ahead::What,
    groups,
    limits::Limits,
    run::{Hears, Over},
    talk::Talk,
    tool::{Asked, Done, Failed, How},
};
use jarvis_operations::Front;
use jarvis_system::scope::Stop;
use script::{Answers, answer, calls, replies};
use serde_json::{Value, json};
use spoken::{
    With, all_do, audit, done, heard, last, replies_kept, requests, roles, text, transcript, users,
    voice,
};

const TOO_LONG: &str = "That took too long, so I stopped.";
const SETTINGS: &str = "[agent]\ntools = \"all\"\n[coding.voice]\nauto = true\n[spotify]\n\
                        client_id = \"0123456789abcdef0123456789abcdef\"\n";
/// So long nobody may be silent here.
const IDLE: Duration = Duration::from_millis(200);

fn forgets_soon(limits: &mut Limits) {
    limits.memory_idle_s = IDLE.as_secs_f64();
}

fn is_silent() {
    thread::sleep(IDLE + Duration::from_millis(50));
}

/// What a search found goes with the conversation, also for words that were heard in PC audio.
#[test]
fn a_silence_ends_a_conversation_with_what_it_found_and_its_session() {
    for (front, whose, is_silent_for_long) in [
        (Front::Voice, users(), true),
        (Front::Ask, users(), true),
        (Front::Voice, heard(), true),
        (Front::Voice, users(), false),
    ] {
        let home = Home::new(SETTINGS);
        let look = calls(&[("weather", json!({"place": "Elsewhere"}))]);
        let answers = vec![look, replies("Mild."), replies("So.")];
        let with = With {
            front,
            groups: &groups::all,
            logs: None,
        };
        let about = format!("{front:?} {whose:?} {is_silent_for_long}");
        with.does(&home, answers, |bench| {
            let mut talk = bench.talk(|limits| {
                assert!((limits.memory_idle_s - 900.0).abs() < 1e-9);
                if is_silent_for_long {
                    forgets_soon(limits);
                }
            });
            bench.says(&mut talk, "How warm is it?", users());
            assert_eq!(bench.web_remembers(), 1, "{about}");
            is_silent();
            bench.says(&mut talk, "And now?", whose);
            let next = &bench.asked()[2];
            let kept = usize::from(!is_silent_for_long);
            assert_eq!(bench.web_remembers(), kept, "{about}");
            let read: &[&str] = if is_silent_for_long {
                &["system", "user"]
            } else {
                &["system", "user", "assistant", "tool", "assistant", "user"]
            };
            assert_eq!(roles(next), read, "{about}");
        });
        let expired = usize::from(is_silent_for_long);
        assert_eq!(audit(&home, "memory_expired").len(), expired, "{about}");
        let kept = transcript(&home);
        let [first, second] = replies_kept(&kept)[..] else {
            panic!("two replies: {about}")
        };
        assert_eq!([first.1, second.1], ["Mild.", "So."], "{about}");
        assert_eq!(first.0 != second.0, is_silent_for_long, "{about}");
        let asked = kept.iter().filter(|line| !line["words"].is_null());
        let asked: Vec<_> = asked.map(|line| text(line, "sessionId")).collect();
        assert_eq!(asked, [first.0, second.0], "{about}");
    }
}

#[test]
fn a_request_that_changes_the_mode_after_a_silence_is_in_one_new_session() {
    let home = Home::new(SETTINGS);
    let switches = |asked: &Asked<'_>| {
        Ok(Done {
            mode: text(&json!(asked.args), "mode").into(),
            ..Done::of("Switching.")
        })
    };
    let coding = calls(&[("switch_model", json!({"mode": "coding"}))]);
    let answers = vec![replies("Hi."), coding, replies("Ready.")];
    voice(&home, &all_do(switches), answers, |bench| {
        let mut talk = bench.talk(forgets_soon);
        bench.says(&mut talk, "Hello.", users());
        is_silent();
        bench.says(&mut talk, "Build me a site.", users());
        let kept = transcript(&home);
        let [(_, "Hi."), (second, "Ready.")] = replies_kept(&kept)[..] else {
            panic!("{kept:#?}")
        };
        assert_eq!(second, talk.conversation.session);
        let of_it = kept.iter().filter(|line| line["sessionId"] == second);
        let of_it = of_it.filter_map(|line| line["mode"].as_str());
        assert_eq!(of_it.collect::<Vec<_>>(), ["normal", "coding"]);
        let first = kept.iter().filter(|line| line["sessionId"] != second);
        assert_eq!(first.count(), 3, "the words, the answer and the reply");
    });
}

/// The first result of a tool says what the model needs to know of it, once in a conversation.
#[test]
fn a_new_conversation_is_told_the_essentials_of_a_tool_again() {
    for (is_silent_before, is_told) in [(false, false), (true, true)] {
        let look = || calls(&[("pc_stats", json!({}))]);
        let answers = vec![look(), replies("Fine."), look(), replies("Fine.")];
        voice(&Home::new(SETTINGS), &all_do(done), answers, |bench| {
            let mut talk = bench.talk(|limits| {
                if is_silent_before {
                    forgets_soon(limits);
                }
            });
            for _ in 0..2 {
                bench.says(&mut talk, "How is the PC?", users());
                is_silent();
            }
            let says = |at: usize| last(&bench.asked()[at]).contains("not the whole report");
            assert_eq!([says(1), says(3)], [true, is_told]);
        });
    }
}

/// Moves back when the conversation in the file was used last.
fn unused_for(home: &Home, seconds: f64) {
    let file = Path::new(&home.place.state).join("conversation.json");
    let mut kept: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
    kept["saved_at"] = (kept["saved_at"].as_f64().unwrap() - seconds).into();
    // Each request in it is older than that. Only the last use counts.
    for turn in kept["turns"].as_array_mut().unwrap() {
        turn["when"] = (turn["when"].as_f64().unwrap() - 5000.0).into();
    }
    fs::write(&file, kept.to_string()).unwrap();
}

/// A page that was read an hour ago makes nothing serious any more. What the user said stays.
#[test]
fn a_long_pause_ends_what_came_from_outside_and_keeps_the_user() {
    for (seconds, is_kept) in [(850.0, true), (950.0, false)] {
        let home = Home::new(SETTINGS);
        let marks = Arc::new(Mutex::new(Vec::new()));
        let notes = marks.clone();
        let tools = all_do(move |asked: &Asked<'_>| {
            if asked.tool.name == "weather" {
                return Ok(Done {
                    origin: "web".into(),
                    ..Done::of("Mild.")
                });
            }
            let outside = &asked.moment.request.outside;
            notes.lock().unwrap().push(outside.contains("memory"));
            done(asked)
        });
        let pause = calls(&[("spotify_pause", json!({}))]);
        let looks = calls(&[("weather", json!({}))]);
        let answers = vec![
            replies("Hi, Sam."),
            looks,
            replies("Mild."),
            pause,
            replies("Paused."),
        ];
        voice(&home, &tools, answers, |bench| {
            let mut talk = bench.jarvis.talk().unwrap();
            bench.says(&mut talk, "My name is Sam.", users());
            bench.says(&mut talk, "How warm is it?", users());
            unused_for(&home, seconds);
            // As after a restart.
            let mut talk = bench.jarvis.talk().unwrap();
            bench.says(&mut talk, "Pause.", users());
            let kept: &[&str] = if is_kept {
                &["My name is Sam.", "How warm is it?", "Pause."]
            } else {
                &["My name is Sam.", "Pause."]
            };
            assert_eq!(requests(&talk.conversation), kept);
        });
        assert_eq!(*marks.lock().unwrap(), [is_kept]);
        let gone = audit(&home, "outside_expired");
        let gone: Vec<_> = gone.iter().map(|line| &line["turns"]).collect();
        assert_eq!(gone.is_empty(), is_kept);
        assert!(gone.iter().all(|turns| **turns == 1), "{gone:?}");
    }
}

fn clock() -> f64 {
    let since = SystemTime::now().duration_since(UNIX_EPOCH);
    since.unwrap().as_secs_f64()
}

#[test]
fn a_request_is_dated_when_it_began() {
    let answered = Arc::new(Mutex::new(0.0));
    let notes = answered.clone();
    let slow: Answers = Box::new(move |_, _| {
        *notes.lock().unwrap() = clock();
        thread::sleep(Duration::from_millis(20));
        Ok(answer(json!({"content": "Hi."}), "stop"))
    });
    let home = Home::new(SETTINGS);
    voice(&home, &all_do(done), vec![slow], |bench| {
        let mut talk = bench.talk(|_| {});
        let before = clock();
        bench.says(&mut talk, "Hello.", users());
        let when = talk.conversation.turns[0].when;
        assert!(before <= when && when <= *answered.lock().unwrap());
    });
}

#[test]
fn a_tool_knows_how_much_time_its_request_has_left() {
    let left = Arc::new(Mutex::new(Vec::new()));
    let notes = left.clone();
    let tools = all_do(move |asked: &Asked<'_>| {
        let left = asked.moment.until - Instant::now();
        notes.lock().unwrap().push(left.as_secs_f64());
        done(asked)
    });
    let slow: Answers = Box::new(|stop, within| {
        thread::sleep(Duration::from_millis(500));
        calls(&[("weather", json!({}))])(stop, within)
    });
    let answers = vec![slow, replies("Mild.")];
    voice(&Home::new(SETTINGS), &tools, answers, |bench| {
        let mut talk = bench.talk(|limits| limits.max_seconds = 60.0);
        bench.says(&mut talk, "How warm is it?", users());
    });
    let left = left.lock().unwrap()[0];
    assert!((30.0..=59.5).contains(&left), "{left}");
}

/// The time counts, whoever took it: many short look-ups or one call that is slow. For its last words a
/// request may take a second more. A model that writes at once may still be told that its next calls came
/// too late, and then the engine words the end of many short ones.
#[test]
fn a_request_that_has_no_time_left_says_so() {
    for (tool, takes, most, says) in [
        ("read_file", 200, 16, ""),
        ("weather", 3500, 1, TOO_LONG),
        (
            "spotify_pause",
            3500,
            1,
            "I paused it. Then I ran out of time.",
        ),
    ] {
        let ran = Arc::new(AtomicUsize::new(0));
        let counts = ran.clone();
        let tools = all_do(move |asked: &Asked<'_>| {
            counts.fetch_add(1, Ordering::Relaxed);
            thread::sleep(Duration::from_millis(takes));
            let spoken = asked.tool.side_effect.then_some("I paused it.");
            Ok(Done {
                spoken: spoken.unwrap_or_default().into(),
                ..Done::of("Fine.")
            })
        });
        let call = |at: usize| match tool {
            "read_file" => calls(&[(tool, json!({"path": format!("~/{at}.md")}))]),
            _ => calls(&[(tool, json!({}))]),
        };
        let answers = (0..60).map(call).collect();
        voice(&Home::new(SETTINGS), &tools, answers, |bench| {
            let mut talk = bench.talk(|limits| {
                limits.max_seconds = 2.0;
                (limits.max_steps, limits.max_tool_calls) = (100, 200);
            });
            let reply = bench.says(&mut talk, "Sort it out.", users());
            assert!(says.is_empty() || reply.text == says, "{tool}: {reply:?}");
            let ran = ran.load(Ordering::Relaxed);
            assert!((1..=most).contains(&ran), "{tool} ran {ran} times");
        });
    }
}

#[test]
fn a_thorough_request_may_take_longer_than_a_quick_one() {
    for (depth, most) in [("quick", 3), ("thorough", 4)] {
        let search = |at: u32| {
            let args = json!({"query": format!("kettle {at}"), "depth": depth});
            calls(&[("web_search", args)])
        };
        let answers = (0..4).map(search).chain([replies("Four kettles.")]);
        let ran = Arc::new(AtomicUsize::new(0));
        let counts = ran.clone();
        let slow = move |asked: &Asked<'_>| {
            counts.fetch_add(1, Ordering::Relaxed);
            thread::sleep(Duration::from_millis(800));
            done(asked)
        };
        let answers = answers.collect();
        voice(&Home::new(SETTINGS), &all_do(slow), answers, |bench| {
            let mut talk = bench.talk(|limits| {
                (limits.max_seconds, limits.thorough_seconds) = (1.0, 30.0);
            });
            let reply = bench.says(&mut talk, "Look into kettles.", users());
            let ran = ran.load(Ordering::Relaxed);
            assert!(ran <= most, "{depth} ran {ran} times");
            if depth == "thorough" {
                assert_eq!((ran, &*reply.text), (4, "Four kettles."));
            }
        });
    }
}

/// Says words over why there is no answer.
#[derive(Default)]
struct SpeaksOver {
    said: Mutex<Vec<String>>,
    over: Mutex<Vec<Over>>,
}

impl Hears for SpeaksOver {
    fn say(&self, words: &str) {
        self.said.lock().unwrap().push(words.into());
    }

    fn until_heard(&self) -> bool {
        let is_first = self.said.lock().unwrap().len() == 1;
        if is_first {
            self.over.lock().unwrap().push(Over {
                text: "Only Saturday.".into(),
                origin: "owner_speech".into(),
                heard: "That took too long".into(),
                overlap: false,
            });
        }
        is_first
    }

    fn is_spoken_over(&self) -> bool {
        !self.over.lock().unwrap().is_empty()
    }

    fn words(&self) -> Vec<Over> {
        std::mem::take(&mut self.over.lock().unwrap())
    }
}

#[test]
fn words_over_a_request_that_ran_out_of_time_get_time_of_their_own() {
    let hears = SpeaksOver::default();
    let hangs: Answers = Box::new(|stop, _| script::waits(stop, Duration::from_secs(30)));
    let slow: Answers = Box::new(|stop, within| {
        thread::sleep(Duration::from_millis(300));
        replies("Saturday is dry.")(stop, within)
    });
    let home = Home::new(SETTINGS);
    voice(&home, &all_do(done), vec![hangs, slow], |bench| {
        let mut talk = bench.talk(|limits| limits.max_seconds = 2.0);
        let reply = bench.hears(&mut talk, "How is the weather?", users(), &hears);
        assert_eq!(reply.text, "Saturday is dry.");
        assert!(
            json!(bench.asked()[1])
                .to_string()
                .contains("Only Saturday.")
        );
    });
    let said = hears.said.lock().unwrap();
    assert!(said[0].starts_with("That took too long"), "{said:?}");
}

/// What the model was read ahead of the first request of a day, or after the user changed what it is told
/// of them, is not what the last request began with.
#[test]
fn instructions_that_changed_are_read_ahead_of_the_next_request() {
    let home = Home::new(SETTINGS);
    let answers = vec![replies("Hi."), replies("It")];
    voice(&home, &all_do(done), answers, |bench| {
        let mut talk = bench.talk(|_| {});
        let reads = |talk: &mut Talk| {
            let (tells, told) = channel();
            let tells = Box::new(move |read| tells.send(read).unwrap());
            let (what, stop) = (What::IfChanged, Stop::default());
            bench.jarvis.reads_ahead(talk, what, &stop, tells);
            told.recv().unwrap()
        };
        let day =
            |date: jiff::ZonedDateTime| date.strftime("\nToday is %A, %-d %B %Y.").to_string();
        let before = day(jiff::ZonedDateTime::now());
        bench.says(&mut talk, "Hello.", users());
        let after = day(jiff::ZonedDateTime::now());
        let prompt = |at: usize| bench.asked()[at][0]["content"].to_string();
        let is_told = |day: &str| prompt(0).contains(&json!(day).to_string().replace('"', ""));
        assert!(is_told(&before) || is_told(&after), "{}", prompt(0));
        if before != after {
            return; // the day ended below it
        }
        assert_eq!(reads(&mut talk), None);
        let file = home.place.settings_file();
        let settings = fs::read_to_string(&file).unwrap();
        fs::write(&file, settings + "[owner]\nname = \"Sam\"\n").unwrap();
        assert_eq!(reads(&mut talk), Some(true));
        assert!(prompt(1).contains("name: Sam."));
    });
}

/// A song is sung in parts. A part that is heard takes none of the request's calls or time, and there is an
/// end to that.
#[test]
fn a_part_of_a_song_takes_no_call_and_no_time() {
    let sings = |parts: usize, takes: u64, says: &str| {
        let part = |at: usize| {
            let notes = [json!({"pitch": "C4", "beats": 1})];
            let args = json!({"song": "", "lyrics": format!("La {at}"), "notes": notes});
            calls(&[("sing", args)])
        };
        let mut answers: Vec<_> = (0..parts).map(part).collect();
        answers.push(replies(says));
        let ran = Arc::new(AtomicUsize::new(0));
        let counts = ran.clone();
        let tools = all_do(move |asked: &Asked<'_>| {
            counts.fetch_add(1, Ordering::Relaxed);
            thread::sleep(Duration::from_millis(takes));
            Ok(Done {
                has_sounded: true,
                ..done(asked)?
            })
        });
        let mut reply = String::new();
        voice(&Home::new(SETTINGS), &tools, answers, |bench| {
            let mut talk = bench.talk(|limits| {
                limits.max_seconds = 1.5;
                (limits.max_steps, limits.max_tool_calls) = (40, 2);
            });
            reply = bench.says(&mut talk, "Sing me a song.", users()).text;
        });
        (ran.load(Ordering::Relaxed), reply)
    };
    assert_eq!(sings(4, 600, "That was it."), (4, "That was it.".into()));
    // Sixteen parts are a long song. After them a part is a call as any other.
    let (ran, _) = sings(24, 0, "That was it.");
    assert_eq!(ran, 18);
}

/// What may have gone through is said, also when nothing else can be.
#[test]
fn a_request_out_of_time_says_what_may_have_gone_through() {
    let tools = all_do(|_: &Asked<'_>| {
        thread::sleep(Duration::from_millis(1200));
        Err(Failed::new(How::Uncertain, "no answer in time"))
    });
    let answers = vec![calls(&[("spotify_pause", json!({}))])];
    voice(&Home::new(SETTINGS), &tools, answers, |bench| {
        let mut talk = bench.talk(|limits| limits.max_seconds = 1.0);
        let reply = bench.says(&mut talk, "Pause.", users());
        let maybe = "What I tried may or may not have gone through.";
        assert_eq!(reply.text, format!("{TOO_LONG} {maybe}"));
    });
}
