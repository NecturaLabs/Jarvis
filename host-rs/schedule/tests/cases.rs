//! When reminders are due and how that is said, for the cases that Python answers too
//! (`contracts/cases/schedule.json`, `tests/test_schedule_cases.py`).

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::sync::LazyLock;

use jarvis_schedule::{
    job::{Action, Due, Job, Repeat, missed, request, unsure},
    times::{earliest, following, plan},
    words::Now,
};
use jiff::{Timestamp, tz::TimeZone};
use serde::Deserialize;
use serde_json::{Value, json};

static CASES: LazyLock<Cases> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/cases/schedule.json")).unwrap()
});

#[derive(Deserialize)]
struct Cases {
    planned: Vec<Planned>,
    following: Vec<Following>,
    earliest: Vec<Following>,
    said: Vec<Said>,
    late: Vec<Late>,
    words: Words,
}

#[derive(Debug, Deserialize)]
#[serde(try_from = "String")]
struct At(Timestamp);

impl TryFrom<String> for At {
    type Error = jiff::Error;

    fn try_from(text: String) -> Result<Self, Self::Error> {
        text.parse().map(Self)
    }
}

#[derive(Deserialize)]
struct Planned {
    zone: String,
    now: At,
    args: Value,
    next: Option<At>,
    said: Option<String>,
    #[serde(default)]
    job: Value,
    wrong: Option<String>,
}

#[derive(Deserialize)]
struct Times {
    repeat: Repeat,
    next: At,
    at: String,
    days: Vec<u8>,
    every: i64,
}

#[derive(Deserialize)]
struct Following {
    zone: String,
    job: Times,
    after: At,
    next: Option<At>,
}

#[derive(Deserialize)]
struct Said {
    zone: String,
    job: Times,
    now: At,
    said: [String; 2],
}

#[derive(Deserialize)]
struct Late {
    action: Action,
    repeat: Repeat,
    late_s: f64,
    missed: bool,
    reminder: String,
}

#[derive(Deserialize)]
struct Words {
    text: String,
    missed: String,
    unsure: String,
    unsure_reminder: String,
    request: String,
}

fn zone(name: &str) -> TimeZone {
    TimeZone::get(name).unwrap()
}

fn epoch(moment: &At) -> f64 {
    moment.0.as_duration().as_secs_f64()
}

fn tea() -> Job {
    Job {
        id: 7,
        action: Action::Remind,
        text: "tea".into(),
        repeat: Repeat::None,
        at: String::new(),
        days: Vec::new(),
        every: 0,
        next: 0.0,
        foreign: false,
        outside: Vec::new(),
    }
}

impl Times {
    fn job(&self) -> Job {
        Job {
            repeat: self.repeat,
            at: self.at.clone(),
            days: self.days.clone(),
            every: self.every,
            next: epoch(&self.next),
            ..tea()
        }
    }
}

#[test]
fn a_job_is_planned_as_asked() {
    let contract: Value =
        serde_json::from_str(include_str!("../../../contracts/schedule.json")).unwrap();
    for case in &CASES.planned {
        let (zone, now, args) = (zone(&case.zone), epoch(&case.now), &case.args);
        let asked = serde_json::from_value(args.clone()).unwrap();
        let planned = plan(&asked, now, 7, &zone);
        if let Some(wrong) = &case.wrong {
            let mut words = contract["wrong"][wrong].as_str().unwrap().to_owned();
            for name in ["repeat", "at"] {
                words = words.replace(&format!("{{{name}}}"), args[name].as_str().unwrap_or(""));
            }
            assert_eq!(planned.unwrap_err().0, words, "{args}");
            continue;
        }
        let job = planned.unwrap();
        let mut expected = json!(tea());
        expected["repeat"] = args.get("repeat").cloned().unwrap_or(json!("none"));
        expected["next"] = epoch(case.next.as_ref().unwrap()).into();
        for (name, value) in case.job.as_object().into_iter().flatten() {
            expected[name] = value.clone();
        }
        assert_eq!(json!(job), expected, "{args}");
        let now = Now {
            epoch: now,
            zone: &zone,
            twelve_hour: true,
        };
        assert_eq!(Some(now.due(&job)), case.said, "{args}");
    }
}

#[test]
fn a_job_is_due_again() {
    for case in &CASES.following {
        let next = following(&case.job.job(), epoch(&case.after), &zone(&case.zone));
        assert_eq!(
            next,
            case.next.as_ref().map(epoch),
            "after {:?}",
            case.after
        );
    }
}

#[test]
fn a_job_comes_sooner_than_a_wrong_clock_said() {
    for case in &CASES.earliest {
        let next = earliest(&case.job.job(), epoch(&case.after), &zone(&case.zone));
        assert_eq!(
            next,
            case.next.as_ref().map(epoch),
            "after {:?}",
            case.after
        );
    }
}

#[test]
fn a_time_is_said() {
    for case in &CASES.said {
        let zone = zone(&case.zone);
        let said = [true, false].map(|twelve_hour| {
            let now = Now {
                epoch: epoch(&case.now),
                zone: &zone,
                twelve_hour,
            };
            now.due(&case.job.job())
        });
        assert_eq!(said, case.said);
    }
}

#[test]
fn a_job_that_came_late() {
    for case in &CASES.late {
        let job = Job {
            action: case.action,
            repeat: case.repeat,
            ..tea()
        };
        let due = Due {
            job,
            late_s: case.late_s,
        };
        assert_eq!(due.is_missed(), case.missed, "{} s", case.late_s);
        assert_eq!(due.reminder("Reminder: "), case.reminder);
    }
}

#[test]
fn the_words_around_a_request() {
    let words = &CASES.words;
    let job = Job {
        action: Action::Do,
        text: words.text.clone(),
        ..tea()
    };
    assert_eq!(missed(&job), words.missed);
    assert_eq!(unsure(&job), words.unsure);
    let reminder = Job {
        action: Action::Remind,
        ..job.clone()
    };
    assert_eq!(unsure(&reminder), words.unsure_reminder);
    assert_eq!(request(&job), words.request);
}
