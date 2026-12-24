//! Sums, the time, reminders, memory and guides: calls of their groups in a home that was made up, done
//! by a toolbox that reaches no network.

mod home;

use std::{
    env,
    fs::{self, Permissions},
    os::unix::fs::PermissionsExt as _,
    path::{Path, PathBuf},
    process::Command,
    sync::{Arc, atomic::Ordering},
    time::{Duration, Instant},
};

use home::{Home, Nowhere, of_chat};
use jarvis_agent::{
    groups,
    tool::{Asked, Desk, Done, Facts, Failed, Given, Group, How, Moment, Once, reported},
};
use jarvis_gate::Request;
use jarvis_operations::{Channel, Operation};
use jarvis_records::{new_session, transcript::Transcript};
use jarvis_services::Mode;
use serde_json::{Value, json};

/// A conversation in a home of its own.
struct Chat {
    _home: Home,
    desk: Desk,
    tools: Vec<Operation>,
    groups: Vec<Box<dyn Group>>,
    wire: Arc<Nowhere>,
}

impl Chat {
    fn new(settings: &str) -> Self {
        Self::in_session(settings, "a")
    }

    fn in_session(settings: &str, session: &str) -> Self {
        Self::at(Home::new(settings), session)
    }

    fn at(home: Home, session: &str) -> Self {
        let wire = Arc::new(Nowhere::default());
        let mut desk = home.desk(wire.clone());
        let tools = of_chat(Mode::Normal, &home).1;
        desk.session = session.into();
        desk.offered = tools.iter().map(|tool| tool.name.clone()).collect();
        Self {
            groups: groups::all(&desk.values, &desk.place, session),
            tools,
            _home: home,
            desk,
            wire,
        }
    }

    fn with<T>(&self, tool: &str, then: impl FnOnce(&Operation, &dyn Group) -> T) -> T {
        let operation = self.tools.iter().find(|one| one.name == tool).unwrap();
        let group = self.groups.iter().find(|group| group.has(tool)).unwrap();
        then(operation, &**group)
    }

    fn asked<T>(
        &self,
        tool: &str,
        args: &Value,
        moment: &Moment,
        then: impl FnOnce(&dyn Group, &Asked<'_>) -> T,
    ) -> T {
        self.with(tool, |tool, group| {
            let args = tool.check(args).unwrap();
            let desk = &self.desk;
            then(
                group,
                &Asked {
                    tool,
                    args: &args,
                    moment,
                    desk,
                },
            )
        })
    }

    /// Does a call as a request does it, but for what the gate decides.
    fn call(&self, tool: &str, args: Value, moment: &Moment) -> Result<Done, Failed> {
        self.asked(tool, &args, moment, |group, asked| {
            let args = group.prepare(asked)?;
            group.run(&Asked {
                args: &args,
                ..*asked
            })
        })
    }

    fn facts(&self, tool: &str, args: Value, moment: &Moment) -> Facts {
        self.asked(tool, &args, moment, |group, asked| group.facts(asked))
            .unwrap()
    }
}

fn moment(request: Request) -> Moment {
    Moment {
        request: Arc::new(request),
        is_contained: false,
        heard: "".into(),
        message: 1,
        beside: 1,
        has_acted: false,
        until: Instant::now() + Duration::from_secs(60),
        given: Arc::new(Given::default()),
        once: Arc::new(Once::default()),
    }
}

fn users() -> Moment {
    moment(Request::default())
}

fn sum(of: &str) -> Value {
    json!({"expression": of})
}

#[test]
fn a_sum_is_written_as_the_settings_and_the_voice_have_it() {
    let said = |settings: &str, channel, of: &str| {
        let mut chat = Chat::new(settings);
        chat.desk.channel = channel;
        chat.call("calculate", sum(of), &users()).unwrap().text
    };
    let spaced = "[format]\nthousands_separator = \" \"\n";
    assert_eq!(said("", Channel::Chat, " 2 * 3 "), "2 * 3 = 6");
    assert_eq!(
        said("", Channel::Voice, "-20 * 50 - .5"),
        "-20 * 50 - .5 = -1,000.5"
    );
    assert_eq!(
        said(spaced, Channel::Chat, "2 ** 20"),
        "2 ** 20 = 1 048 576"
    );
    assert_eq!(said(spaced, Channel::Voice, "2 ** 20"), "2 ** 20 = 1048576");
    assert_eq!(said("", Channel::Chat, "10 ** 30"), "10 ** 30 = 1e+30");
}

#[test]
fn a_sum_without_an_answer_says_what_is_wrong_with_it() {
    let chat = Chat::new("");
    let said = |of: &str| {
        let done = chat.call("calculate", sum(of), &users()).unwrap();
        assert!(!done.is_ok);
        done.text
    };
    assert_eq!(
        said("1 / 0"),
        "Failed: \"1 / 0\" could not be worked out: you can't divide by zero. Tell the owner in a few words."
    );
    assert!(said("{why} +").starts_with("Failed: \"{why} +\" could not be worked out: it is not"));
    assert!(said("2 +").ends_with("Write it again correctly and call it again."));
}

#[test]
fn a_sum_of_numbers_that_nobody_gave_is_refused_once() {
    let chat = Chat::new("");
    let mut now = moment(Request::default());
    now.given = Arc::new(Given {
        words: vec!["I drove 12,345 miles.".into()],
        remembered: vec!["It was 4711 before.".into()],
        results: vec!["8.125".into()],
    });
    let how = |of: &str, now: &Moment| chat.call("calculate", sum(of), now).map_err(|no| no.how);
    assert!(how("12345 + 4711 * 8.125 / 100", &now).unwrap().is_ok);
    assert_eq!(how("98765 + 1", &now).unwrap_err(), How::Nudged);
    let nudged = chat.call("calculate", sum("98763 + 1"), &now).unwrap_err();
    let told = reported(&nudged, "").done.text;
    assert!(
        told.starts_with("Refused: the numbers in that sum"),
        "{told}"
    );
    // It was written before the model read of that.
    assert_eq!(how("(98765+1)", &now).unwrap_err(), How::Nudged);
    assert_eq!(how("98765 / 0", &now).unwrap_err(), How::Nudged);
    assert!(!how("98765 +", &now).unwrap().is_ok);
    now.message = 2;
    assert!(how("98765 + 1", &now).unwrap().is_ok);
    assert_eq!(how("98764 + 2", &now).unwrap_err(), How::Nudged);
    let answer = chat.with("calculate", |_, group| {
        group.answer_in("98765 + 1 = 98,766").to_owned()
    });
    assert_eq!(answer, "98,766");
}

/// However many were refused, none is forgotten and refused a second time.
#[test]
fn a_refused_sum_is_made_again_after_many_others_were_refused() {
    let chat = Chat::new("");
    let mut now = users();
    let mut makes = |of: String| {
        now.message += 1;
        chat.call("calculate", sum(&of), &now).map_err(|no| no.how)
    };
    for other in 0..64 {
        let refused = makes(format!("12345 + {other}")).unwrap_err();
        assert_eq!(refused, How::Nudged, "{other}");
    }
    // One more than are kept runs at once.
    let past = makes("12345 + 999".into()).unwrap().text;
    assert_eq!(past, "12345 + 999 = 13,344");
    for other in [0, 63] {
        assert!(makes(format!("12345 + {other}")).unwrap().is_ok, "{other}");
    }
}

#[test]
fn the_time_is_that_of_this_pc_or_of_a_place() {
    let chat = Chat::new("[clock]\ntwelve_hour = true\n");
    let time = |args: Value, now: &Moment| chat.call("time_now", args, now);
    let here = time(json!({}), &users()).unwrap();
    assert!(
        here.text.starts_with("Time: ") && here.spoken.starts_with("It's "),
        "{here:?}"
    );
    assert!(
        here.text.contains("AM") || here.text.contains("PM"),
        "{here:?}"
    );
    let there = time(json!({"place": "Japan", "what": "date"}), &users()).unwrap();
    assert!(there.text.starts_with("Date in Japan (JP): "), "{there:?}");
    assert_eq!(chat.wire.0.load(Ordering::Relaxed), 0);
    // What is read in a file is not sent out as the name of a place.
    let read = Request {
        outside: ["file".to_owned()].into_iter().collect(),
        ..Request::default()
    };
    let phone = json!({"place": "+44 20 7946 0958"});
    let refused = time(phone.clone(), &moment(read)).unwrap_err();
    assert_eq!(refused.how, How::Refused, "{refused:?}");
    assert_eq!(chat.wire.0.load(Ordering::Relaxed), 0);
    let unknown = time(json!({"place": "Tideswell"}), &users()).unwrap_err();
    assert_eq!(unknown.how, How::Failed);
    assert_eq!(time(phone, &users()).unwrap_err().how, How::Failed);
    assert!(chat.wire.0.load(Ordering::Relaxed) > 0);
}

/// A request that text of this kind came into.
fn read(origin: &str) -> Moment {
    moment(Request {
        outside: [origin.to_owned()].into_iter().collect(),
        ..Request::default()
    })
}

#[test]
fn a_reminder_is_set_listed_and_cancelled() {
    let chat = Chat::new("[clock]\ntwelve_hour = false\n");
    let call = |tool, args| chat.call(tool, args, &users());
    let none = call("schedule_list", json!({})).unwrap();
    assert_eq!(none.spoken, "You have no reminders or scheduled requests.");
    let tea = json!({"action": "remind", "text": "Tea", "at": "07:30", "repeat": "daily"});
    let set = call("schedule_add", tea.clone()).unwrap();
    assert_eq!(set.text, "Added reminder 1: \"Tea\", every day at 7:30.");
    assert!(set.spoken.starts_with("I'll remind you every day at 7:30."));
    let listed = call("schedule_list", json!({})).unwrap();
    assert!(listed.text.starts_with("1. reminder \"Tea\""));
    assert_eq!((&*listed.origin, &*listed.spoken), ("tool_status", ""));
    let about = |tool, args| chat.asked(tool, &args, &users(), |group, asked| group.summary(asked));
    assert_eq!(
        about("schedule_add", tea),
        "set a reminder every day at 7:30 saying \"Tea\""
    );
    assert_eq!(
        about("schedule_cancel", json!({"id": "1"})),
        "cancel the reminder \"Tea\""
    );
    let gone = call("schedule_cancel", json!({"id": "1"})).unwrap();
    assert_eq!(gone.text, "Cancelled the reminder \"Tea\".");
    let unknown = call("schedule_cancel", json!({"id": "1"})).unwrap();
    assert!(!unknown.is_ok && unknown.text.starts_with("Failed: there is no job 1."));
    let wrong = call("schedule_add", json!({"action": "remind", "text": "Tea"})).unwrap_err();
    assert_eq!(wrong.how, How::Failed);
    assert!(
        wrong.why.ends_with("Call it again with that corrected."),
        "{}",
        wrong.why
    );
}

#[test]
fn a_request_for_later_is_serious_beside_the_words_of_others() {
    let chat = Chat::new("");
    let asks = |action: &str| json!({"action": action, "text": "Read it", "in_minutes": 5});
    let heard = moment(Request {
        foreign: true,
        delegated: true,
        ..Request::default()
    });
    assert!(
        chat.facts("schedule_add", asks("do"), &users())
            .serious
            .is_empty()
    );
    for beside in [&heard, &read("web"), &read("file")] {
        assert!(
            !chat
                .facts("schedule_add", asks("do"), beside)
                .serious
                .is_empty()
        );
        assert!(
            chat.facts("schedule_add", asks("remind"), beside)
                .serious
                .is_empty()
        );
    }
    // Even one that the gate let through is not set.
    let refused = chat.call("schedule_add", asks("do"), &heard).unwrap_err();
    assert!(
        refused.why.contains("only when the owner asks"),
        "{}",
        refused.why
    );
    // Nor for a job that is due now, or when something played just before the user spoke.
    let beside = |request: Request| {
        let outside = ["web".to_owned()].into();
        moment(Request { outside, ..request })
    };
    let due = beside(Request {
        scheduled: true,
        ..Request::default()
    });
    let unclear = beside(Request {
        overlap: true,
        ..Request::default()
    });
    for now in [due, unclear] {
        let refused = chat.call("schedule_add", asks("do"), &now).unwrap_err();
        assert_eq!(
            refused.why,
            "a request to act later on its own is set only when the owner asks for it in their own words. Tell the owner that it was not set."
        );
    }
    // The words of a job that was set beside a page may be those of the page.
    chat.call("schedule_add", asks("remind"), &read("web"))
        .unwrap();
    let listed = chat.call("schedule_list", json!({}), &users()).unwrap();
    assert_eq!(listed.origin, "model");
    let gone = chat
        .call("schedule_cancel", json!({"id": "1"}), &users())
        .unwrap();
    assert_eq!(gone.origin, "model");
}

#[test]
fn a_file_of_reminders_that_was_damaged_is_told_of_once_it_is_known() {
    let chat = Chat::new("");
    let file = Path::new(&chat.desk.place.state).join("schedule.json");
    fs::write(&file, "{").unwrap();
    fs::set_permissions(&file, Permissions::from_mode(0o600)).unwrap();
    chat.call("schedule_list", json!({}), &users()).unwrap();
    let tea = json!({"action": "remind", "text": "Tea", "in_minutes": 5});
    chat.call("schedule_add", tea, &users()).unwrap();
    let kept: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
    let first = kept["jobs"][0]["text"].as_str().unwrap();
    assert!(first.contains("were damaged"), "{kept}");
}

/// A request heard in PC audio, one of a schedule and one that PC audio played beside.
fn not_the_users() -> [Moment; 3] {
    let no = Request::default;
    [
        Request {
            foreign: true,
            delegated: true,
            ..no()
        },
        Request {
            scheduled: true,
            ..no()
        },
        Request {
            foreign: true,
            ..no()
        },
    ]
    .map(moment)
}

#[test]
fn a_memory_is_kept_found_corrected_and_forgotten() {
    let chat = Chat::new("");
    let now = users();
    let call = |tool, args| chat.call(tool, args, &now).unwrap();
    let nothing = call("memory_search", json!({"query": "tea"}));
    assert!(nothing.text.contains("holds nothing yet"));
    assert!(now.once.knows("empty-memory"));
    let kept = call(
        "memory_save",
        json!({"text": "The kettle is blue.", "topics": ["tea"]}),
    );
    assert!(
        kept.is_ok && kept.text.starts_with("Memory [1] kept"),
        "{kept:?}"
    );
    assert!(!now.once.knows("empty-memory"));
    let found = call("memory_search", json!({"query": "kettle"}));
    assert!(found.text.contains("The kettle is blue."), "{found:?}");
    let close = call("memory_save", json!({"text": "The kettle is very blue."}));
    assert!(!close.is_ok && !close.is_uncertain, "{close:?}");
    let green = json!({"text": "The kettle is green.", "replaces": 1});
    let bound = chat.asked("memory_save", &green, &now, |group, asked| {
        group.prepare(asked)
    });
    let bound = bound.unwrap();
    assert_eq!(bound["was"], "The kettle is blue.");
    // Another front corrected it meanwhile, so the call is for words that are gone.
    call(
        "memory_save",
        json!({"text": "The kettle is red.", "replaces": 1}),
    );
    let late = chat.asked("memory_save", &green, &now, |group, asked| {
        let args = &bound;
        group.run(&Asked { args, ..*asked })
    });
    let late = late.unwrap();
    assert!(
        !late.is_ok && late.text.contains("changed since this was asked"),
        "{late:?}"
    );
    let gone = call("memory_forget", json!({"id": 1}));
    assert_eq!(gone.text, "Memory [1] is forgotten. Say so in a few words.");
}

#[test]
fn only_what_the_user_asks_for_now_reaches_what_is_kept() {
    let chat = Chat::new("");
    let calls = [
        ("memory_save", json!({"text": "The kettle is blue."})),
        ("memory_search", json!({"query": "kettle"})),
        ("memory_forget", json!({"id": 1})),
        ("remember", json!({"note": "Be brief."})),
        ("set_persona", json!({"style": "like a pirate"})),
        ("set_owner_details", json!({"name": "Robin"})),
        ("search_transcripts", json!({"query": "kettle"})),
    ];
    for now in not_the_users() {
        for (tool, args) in &calls {
            let refused = chat.call(tool, args.clone(), &now).unwrap_err();
            assert_eq!(refused.how, How::Refused, "{tool}: {}", refused.why);
        }
    }
    let near = moment(Request {
        overlap: true,
        ..Request::default()
    });
    let refused = chat.call("set_persona", json!({"style": "like a pirate"}), &near);
    assert_eq!(refused.unwrap_err().how, How::Refused);
    let place = &chat.desk.place;
    let state = Path::new(&place.state);
    for file in ["memory.sqlite", "notes.json", "persona.json"] {
        assert!(!state.join(file).exists(), "{file}");
    }
    assert!(
        !fs::read_to_string(chat.desk.place.settings_file())
            .unwrap()
            .contains("Robin")
    );

    // In the sandbox it counts as the user's own, and what it leaves is marked.
    let [mut heard, ..] = not_the_users();
    heard.is_contained = true;
    chat.call("remember", json!({"note": "Be brief."}), &heard)
        .unwrap();
    let kept = fs::read_to_string(state.join("notes.json")).unwrap();
    assert!(kept.contains("\"heard\""), "{kept}");
}

#[test]
fn what_stays_is_serious_beside_the_words_of_others() {
    let chat = Chat::new("");
    let calls = [
        ("memory_save", json!({"text": "a"}), true),
        ("memory_forget", json!({"id": 1}), true),
        ("remember", json!({"note": "a"}), true),
        ("set_owner_details", json!({"name": "a"}), true),
        ("set_persona", json!({"style": "a"}), false),
        ("memory_search", json!({}), false),
        ("search_transcripts", json!({"query": "a"}), false),
    ];
    for (tool, args, is_serious) in calls {
        let is = |now: &Moment| !chat.facts(tool, args.clone(), now).serious.is_empty();
        assert!(!is(&users()), "{tool}");
        assert_eq!(is(&read("web")), is_serious, "{tool}");
        assert_eq!(is(&read("file")), is_serious, "{tool}");
    }
    // It comes back as the words of others.
    let text = json!({"text": "The kettle is blue."});
    chat.call("memory_save", text, &read("web")).unwrap();
    let found = chat.call("memory_search", json!({}), &users()).unwrap();
    assert_eq!(found.origin, "transcript");
    let refused = chat.call(
        "memory_save",
        json!({"text": "A.", "replaces": 7}),
        &users(),
    );
    assert_eq!(refused.unwrap_err().how, How::Failed);
}

#[test]
fn notes_a_style_and_details_are_kept_for_later_requests() {
    let chat = Chat::new("");
    let call = |tool, args, now: &Moment| chat.call(tool, args, now);
    let noted = call("remember", json!({"note": "Be brief."}), &users()).unwrap();
    assert!(
        noted.text.contains("They are now numbered: 1. Be brief."),
        "{noted:?}"
    );
    let bound = json!({"remove": 1});
    let bound = chat.asked("remember", &bound, &users(), |group, asked| {
        group.prepare(asked)
    });
    assert_eq!(bound.unwrap()["drops"], json!(["Be brief."]));

    let styled = call("set_persona", json!({"style": "like a pirate"}), &users()).unwrap();
    assert!(
        styled
            .text
            .starts_with("From now on you talk in that style."),
        "{styled:?}"
    );
    let language = json!({"language": "fr"});
    let said = |words: &str| {
        moment(Request {
            words: vec![words.into()],
            ..Request::default()
        })
    };
    let refused = call("set_persona", language.clone(), &said("Talk nicer")).unwrap_err();
    assert_eq!(refused.how, How::Refused);
    assert!(
        refused.why.contains("do not name French"),
        "{}",
        refused.why
    );
    call("set_persona", language, &said("Speak French")).unwrap();

    let named = call("set_owner_details", json!({"name": "Robin"}), &users()).unwrap();
    assert!(named.text.contains("name: Robin"), "{named:?}");
    let settings = fs::read_to_string(chat.desk.place.settings_file()).unwrap();
    assert!(settings.contains("Robin"));
}

#[test]
fn a_conversation_is_cleared_once_its_request_is_over() {
    let chat = Chat::new("");
    let clear = |now: &Moment| chat.call("forget_conversation", json!({}), now);
    let done = clear(&users()).unwrap();
    assert!(done.forgets && done.text.contains("once this reply ends"));
    let [granted, due, heard] = not_the_users();
    assert!(clear(&granted).unwrap().forgets);
    for now in [due, heard] {
        assert_eq!(clear(&now).unwrap_err().how, How::Failed);
    }
}

/// The home folder of this test, run once more in a process of its own: a search finds the sessions by
/// what the environment says. None in the first one.
fn in_a_home_of_its_own(test: &str) -> Option<PathBuf> {
    const MARK: &str = "JARVIS_TEST_HOME";
    if let Some(home) = env::var_os(MARK) {
        return Some(home.into());
    }
    let home = tempfile::tempdir().unwrap();
    let mut again = Command::new(env::current_exe().unwrap());
    again.args(["--exact", test]).env(MARK, home.path());
    again.env("HOME", home.path());
    for name in ["XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"] {
        again.env_remove(name);
    }
    let ended = again.output().unwrap();
    let said = String::from_utf8_lossy(&ended.stdout);
    assert!(
        ended.status.success() && said.contains("1 passed"),
        "{said}"
    );
    None
}

#[test]
fn earlier_sessions_are_searched_and_the_one_in_progress_is_not() {
    let test = "earlier_sessions_are_searched_and_the_one_in_progress_is_not";
    let Some(home) = in_a_home_of_its_own(test) else {
        return;
    };
    let state = home.join(".local/state/jarvis-host");
    fs::create_dir_all(&state).unwrap();
    let session = |words: &str| {
        let session = new_session().unwrap();
        let kept = Transcript::on_pc(&state, &session, "ask").unwrap();
        kept.request(words, &[]).unwrap();
        session
    };
    let before = session("Where is the blue kettle?");
    let now = session("Where was that kettle again?");
    let chat = Chat::in_session("", &now);
    let search = |args| chat.call("search_transcripts", args, &users());
    let found = search(json!({"query": "kettle"})).unwrap();
    assert!(
        found.text.contains("blue kettle") && !found.text.contains("again"),
        "{found:?}"
    );
    assert_eq!(found.origin, "transcript");
    let tag = &before[before.len() - 6..];
    let whole = search(json!({"session": tag})).unwrap();
    assert!(
        whole.text.contains("That is the whole session"),
        "{whole:?}"
    );
    let none = search(json!({"query": "teapot"})).unwrap();
    assert_eq!(none.origin, "tool_status");
    let looks_for = |args: Value| {
        chat.with("search_transcripts", |tool, group| {
            group.looks_for(&tool.name, args.as_object().unwrap())
        })
    };
    assert_eq!(looks_for(json!({"query": "tea"})).as_deref(), Some("tea"));
    assert_eq!(looks_for(json!({"query": "tea", "session": tag})), None);

    // The sandbox knows no session but its own.
    let trial = new_session().unwrap();
    fs::create_dir(state.join("sandbox")).unwrap();
    let kept = Transcript::on_pc(&state.join("sandbox"), &trial, "ask").unwrap();
    kept.request("Paint the kettle red.", &[]).unwrap();
    let mut chat = chat;
    chat.desk.place.sandbox = true;
    chat.groups = groups::all(&chat.desk.values, &chat.desk.place, "");
    let found = chat.call("search_transcripts", json!({"query": "kettle"}), &users());
    let found = found.unwrap().text;
    assert!(
        found.contains("Paint the kettle") && !found.contains("blue"),
        "{found}"
    );
}

#[test]
fn a_guide_is_read_as_the_settings_and_the_tools_have_it() {
    let chat = Chat::new("[files]\nread_roots = [\"~/Books\", \"~/Books/new\"]\n");
    let read = |name: &str| chat.call("read_skill", json!({"name": name}), &users());
    let files = read("files").unwrap();
    assert_eq!(files.origin, "tool_status");
    assert!(
        files.text.contains("`~/Books` and `~/Documents/Jarvis`"),
        "{}",
        files.text
    );
    assert!(
        !files.text.contains("~/Books/new") && !files.text.contains("{"),
        "{}",
        files.text
    );
    let mut few = Chat::new("");
    let search = |chat: &Chat| {
        let args = json!({"name": "web-research"});
        chat.call("read_skill", args, &users()).unwrap().text
    };
    assert!(search(&few).contains("use reddit_search"));
    few.desk.offered.retain(|tool| tool != "reddit_search");
    assert!(!search(&few).contains("use reddit_search"));
    few.desk.offered.retain(|tool| tool == "read_skill");
    let refused = few.call("read_skill", json!({"name": "files"}), &users());
    assert_eq!(refused.unwrap_err().how, How::Failed);
}

#[test]
fn a_guide_of_the_users_own_is_of_the_time_its_list_was_made() {
    let home = Home::new("");
    let own = Path::new(&home.place.config).join("skills");
    fs::create_dir_all(&own).unwrap();
    let guide = own.join("tea.md");
    fs::write(
        &guide,
        "---\ndescription: How to make tea.\n---\nWarm {the} pot.\n",
    )
    .unwrap();
    home.setup(Mode::Normal, false).unwrap();
    fs::write(
        &guide,
        "---\ndescription: How to make tea.\n---\nBreak the pot.\n",
    )
    .unwrap();
    let chat = Chat::at(home, "a");
    let read = chat
        .call("read_skill", json!({"name": "tea"}), &users())
        .unwrap();
    assert_eq!(
        (&*read.text, &*read.origin),
        ("Warm {the} pot.\n", "tool_status")
    );
}

#[test]
fn a_plugin_that_an_update_left_half_done_still_gives_its_guides() {
    let data = tempfile::tempdir().unwrap();
    let settings = format!(
        "data_dir = {:?}\n[plugins]\nmarketplaces = [\"tea-people/pots\"]\nenabled = [\"brew@pots\"]\n",
        data.path()
    );
    let kept = data.path().join("plugins/marketplaces");
    // An update puts the old folder aside, and then the new one in its place.
    let aside = kept.join(".github.com-tea-people-pots.git-3d10b0cb0beb.old");
    let guide = aside.join("brew/skills/warm");
    fs::create_dir_all(&guide).unwrap();
    fs::create_dir_all(aside.join(".claude-plugin")).unwrap();
    let market = json!({
        "name": "pots",
        "owner": {"name": "a"},
        "plugins": [{"name": "brew", "source": "./brew", "description": "Tea"}],
    });
    let market = market.to_string();
    fs::write(aside.join(".claude-plugin/marketplace.json"), market).unwrap();
    let text = "---\nname: warm\ndescription: How to warm a pot.\n---\nWarm the pot.\n";
    fs::write(guide.join("SKILL.md"), text).unwrap();
    let chat = Chat::new(&settings);
    let warm = json!({"name": "brew:warm"});
    let read = chat.call("read_skill", warm, &users()).unwrap();
    assert_eq!(read.origin, "plugin_skill");
    assert!(read.text.contains("Warm the pot."), "{}", read.text);
}

#[test]
fn jarvis_tells_what_it_goes_by_and_reads_its_own_settings_as_data() {
    let session = "20260102-030405-abcdef";
    let settings = "[persona]\nname = \"Friday\"\n[owner]\nname = \"Robin\"\n";
    let chat = Chat::in_session(settings, session);
    let about = chat.call("about_jarvis", json!({}), &users()).unwrap();
    assert_eq!(about.origin, "tool_status");
    for told in ["Friday", "1.2.3", session] {
        assert!(about.text.contains(told), "{told}: {}", about.text);
    }
    assert!(!about.text.contains("Robin"), "{}", about.text);
    let read = |args| chat.call("read_jarvis_file", args, &users());
    let config = read(json!({"file": "config"})).unwrap();
    assert_eq!(config.origin, "file");
    assert!(config.text.contains("Friday"), "{}", config.text);
    let none = read(json!({"file": "config", "section": "tea"})).unwrap_err();
    // It names the sections that the file has.
    assert_eq!((none.how, &*none.origin), (How::Failed, "file"));
}
