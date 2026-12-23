//! Sums, the time, reminders, memory and guides: calls of their groups in a home that was made up, done
//! by a toolbox that reaches no network.

mod home;

use std::{
    fs::{self, Permissions},
    os::unix::fs::PermissionsExt as _,
    path::Path,
    sync::{Arc, atomic::Ordering},
    time::{Duration, Instant},
};

use home::{Home, Nowhere};
use jarvis_agent::{
    groups,
    setup::Setup,
    tool::{Asked, Desk, Done, Facts, Failed, Given, Group, How, Moment, Once},
};
use jarvis_gate::Request;
use jarvis_operations::{Channel, Front, Operation};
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
        let home = Home::new(settings);
        let wire = Arc::new(Nowhere::default());
        let mut desk = home.desk(wire.clone());
        let values = home.place.settings().unwrap().values;
        let (front, mode) = (Front::Acp, Mode::Normal);
        let setup = Setup::of(front, mode, false, &values, &home.place, "1.2.3").unwrap();
        desk.offered = setup.tools.iter().map(|tool| tool.name.clone()).collect();
        Self {
            groups: groups::all(&desk.values, &desk.place, "a"),
            tools: setup.tools,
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
    let secret = json!({"place": "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"});
    let refused = time(secret, &moment(read)).unwrap_err();
    assert_eq!(refused.how, How::Refused, "{refused:?}");
    assert_eq!(chat.wire.0.load(Ordering::Relaxed), 0);
    let unknown = time(json!({"place": "Tideswell"}), &users()).unwrap_err();
    assert_eq!(unknown.how, How::Failed);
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
