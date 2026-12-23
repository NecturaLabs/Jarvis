//! The tools `schedule_add`, `schedule_list` and `schedule_cancel`, and what the voice service asks of the
//! jobs.

use std::{
    collections::HashMap,
    path::PathBuf,
    time::{Duration, SystemTime},
};

use jarvis_system::until::Until;
use jarvis_tools_web::text::{one_line, strip};
use jiff::tz::TimeZone;
use rustix::time::{ClockId, clock_gettime};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};

use crate::{
    facts::{FACTS, said, unread},
    job::{Action, Job},
    memory::Memory,
    store::{No, Outcome, Ran, Store},
    times::{Asked, plan},
    words::Now,
};

const TOOLS: [&str; 8] = [
    "schedule_add",
    "schedule_list",
    "schedule_cancel",
    "schedule_add_summary",
    "schedule_cancel_summary",
    "schedule_take",
    "schedule_begin",
    "schedule_note",
];

/// What Python says with each call.
#[derive(Deserialize)]
struct Setting {
    /// The file of jobs.
    file: PathBuf,
    /// How many seconds to wait for the file's lock.
    #[serde(default)]
    wait: f64,
    /// Until when the call may still change something. One that does not say may not.
    #[serde(default)]
    until: Until,
    #[serde(default)]
    twelve_hour: bool,
    /// Whether the voice service runs, which says what is due.
    #[serde(default)]
    voice: bool,
    caller: Option<Caller>,
    /// Seconds since 1970, in a test.
    now: Option<f64>,
    /// The seconds of the clock that nobody sets, in a test.
    steady: Option<f64>,
    /// What Python knows of the jobs besides the file. It gets it back as it is then.
    memory: Memory,
}

/// Whose request it is (`jarvis.operations.Request`).
#[derive(Deserialize)]
struct Caller {
    /// Heard in what the PC plays, and not from the user.
    foreign: bool,
    /// It runs because a job fell due.
    scheduled: bool,
    /// The PC played something that may have been taken for the user's words.
    overlap: bool,
    /// Where the text of others came from that it read.
    outside: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Cancel {
    id: String,
}

#[derive(Deserialize)]
struct Begin {
    job: Job,
}

#[derive(Deserialize)]
struct Note {
    job: Job,
    outcome: Outcome,
}

/// What a tool answers.
#[derive(Default, Serialize)]
struct Said {
    text: String,
    /// The same for the user's ears, or nothing for the model to put into words.
    spoken: String,
    is_failed: bool,
    /// It holds words that others could have steered, so they are no instructions.
    is_models: bool,
}

/// Which job a call names.
enum Which {
    All,
    One(i64),
    /// More digits than any number has.
    None,
}

pub fn knows(name: &str) -> bool {
    TOOLS.contains(&name)
}

/// Does one call in the user's time zone, and nothing when Python must, with nothing begun. It waits for the
/// file's lock.
pub fn call(name: &str, args: Value, setting: Value, zone: &TimeZone) -> Option<Value> {
    let setting: Setting = read(setting)?;
    let clock = || setting.now.unwrap_or_else(now);
    let mut store = Store {
        path: &setting.file,
        wait: Duration::try_from_secs_f64(setting.wait).unwrap_or_default(),
        until: setting.until,
        clock: &clock,
        steady: setting.steady.unwrap_or_else(steady),
        memory: setting.memory.clone(),
    };
    let words = || Now {
        epoch: clock(),
        zone,
        twelve_hour: setting.twelve_hour,
    };
    let mut said = match name {
        "schedule_add" => answer(add(&read(args)?, &setting, &mut store, &words())),
        "schedule_list" => answer(list(&mut store, &words())),
        "schedule_cancel" => answer(cancel(&read(args)?, &mut store)),
        "schedule_add_summary" => {
            let is_users = !is_serious(&args, setting.caller.as_ref());
            answer(Ok(json!({"text": add_summary(&args, is_users, &words())})))
        }
        "schedule_cancel_summary" => answer(Ok(
            json!({"text": cancel_summary(&read(args)?, &mut store)}),
        )),
        "schedule_take" => answer(store.take(zone)),
        "schedule_begin" => {
            let Begin { job } = read(args)?;
            answer(store.begin(&job).map(|begun| json!({"begun": begun})))
        }
        "schedule_note" => {
            let Note { job, outcome } = read(args)?;
            answer(store.note(&job, outcome).map(|()| json!({})))
        }
        _ => return None,
    };
    // Also after a failure: what the store learned of the file is true all the same.
    said["memory"] = json!(store.memory);
    Some(said)
}

fn read<T: DeserializeOwned>(value: Value) -> Option<T> {
    serde_json::from_value(value).ok()
}

fn answer(done: Result<impl Serialize, No>) -> Value {
    match done {
        Ok(done) => json!({"done": done}),
        Err(No::Busy) => json!({"failed": format!("{}.", unread("busy")), "is_busy": true}),
        Err(No::Said(text)) => json!({"failed": text}),
    }
}

fn now() -> f64 {
    let now = SystemTime::now().duration_since(SystemTime::UNIX_EPOCH);
    now.unwrap_or_default().as_secs_f64()
}

/// The seconds of the clock that also runs while the PC sleeps.
#[expect(
    clippy::cast_precision_loss,
    reason = "seconds since the start of the PC"
)]
fn steady() -> f64 {
    let now = clock_gettime(ClockId::Boottime);
    now.tv_sec as f64 + now.tv_nsec as f64 / 1e9
}

/// Whether it sets a request that acts later on its own, beside words that are not the user's.
fn is_serious(args: &Value, caller: Option<&Caller>) -> bool {
    args["action"] == "do"
        && caller.is_none_or(|caller| caller.foreign || !caller.outside.is_empty())
}

fn kind(job: &Job) -> String {
    let name = match job.action {
        Action::Remind => "reminder",
        Action::Do => "request",
    };
    said(name, &[])
}

/// What names a job in words. Those of the job may hold braces, and are not looked at again.
fn about(name: &str, job: &Job, when: &str) -> String {
    let with = [
        ("id", &*job.id.to_string()),
        ("kind", &kind(job)),
        ("text", &job.text),
        ("when", when),
    ];
    said(name, &with)
}

fn is_models<'a>(mut jobs: impl Iterator<Item = &'a Job>) -> bool {
    jobs.any(|job| job.foreign || !job.outside.is_empty())
}

fn add(args: &Value, setting: &Setting, store: &mut Store<'_>, now: &Now<'_>) -> Result<Said, No> {
    let caller = setting.caller.as_ref();
    let is_users = caller.is_some_and(|by| !(by.foreign || by.overlap || by.scheduled));
    if is_serious(args, caller) && !is_users {
        return Err(No::Said(format!("{}.", said("not_now", &[]))));
    }
    let asked =
        Asked::deserialize(args).map_err(|_| No::Said(said("again", &[("why", "text")])))?;
    let (foreign, outside) = caller.map_or((false, &[][..]), |by| (by.foreign, &by.outside));
    let job = store.add(&asked, now.zone, foreign, outside)?;
    let when = now.due(&job);
    let is_request = job.action == Action::Do;
    let spoken = if is_request {
        "request_spoken"
    } else {
        "remind_spoken"
    };
    let mut spoken = said(spoken, &[("when", &when)]);
    if !setting.voice {
        spoken += &said("no_voice", &[]);
    }
    let mut text = about("added", &job, &when);
    if is_request {
        text += &said("added_request", &[]);
    }
    Ok(Said {
        text,
        spoken,
        ..Said::default()
    })
}

fn list(store: &mut Store<'_>, now: &Now<'_>) -> Result<Said, No> {
    let (jobs, results) = store.listing()?;
    if jobs.is_empty() && results.is_empty() {
        return Ok(Said {
            text: said("none", &[]),
            spoken: said("none_spoken", &[]),
            ..Said::default()
        });
    }
    let last: HashMap<_, _> = results.iter().map(|ran| (ran.job.id, ran)).collect();
    let mut lines: Vec<_> = jobs
        .iter()
        .map(|job| {
            let ran = last.get(&job.id).map(|ran| last_run(ran, now));
            about("job", job, &now.due(job)) + &ran.unwrap_or_default()
        })
        .collect();
    let is_gone = |ran: &&Ran| jobs.iter().all(|job| job.id != ran.job.id);
    let gone: Vec<_> = results.iter().filter(is_gone).collect();
    if !gone.is_empty() {
        let title = if jobs.is_empty() { "all_gone" } else { "gone" };
        lines.push(said(title, &[]));
    }
    lines.extend(
        gone.iter()
            .map(|ran| about("job_ran", &ran.job, "") + &last_run(ran, now)),
    );
    Ok(Said {
        text: lines.join("\n"),
        is_models: is_models(jobs.iter().chain(gone.iter().map(|ran| &ran.job))),
        ..Said::default()
    })
}

fn last_run(ran: &Ran, now: &Now<'_>) -> String {
    let is_said = ran.job.action == Action::Remind && ran.outcome == Outcome::Completed;
    let outcome = if is_said {
        said("was_said", &[])
    } else {
        FACTS.outcomes[ran.outcome.name()].clone()
    };
    said(
        "last_run",
        &[("when", &now.on_day(ran.at)), ("outcome", &outcome)],
    )
}

fn which(id: &str) -> Option<Which> {
    let id = strip(id);
    if id.eq_ignore_ascii_case("all") {
        return Some(Which::All);
    }
    let is_number = !id.is_empty() && id.bytes().all(|byte| byte.is_ascii_digit());
    is_number.then(|| id.parse().map_or(Which::None, Which::One))
}

fn cancel(asked: &Cancel, store: &mut Store<'_>) -> Result<Said, No> {
    let which = which(&asked.id).ok_or_else(|| No::Said(said("id", &[])))?;
    let gone = store.cancel(match which {
        Which::All => None,
        Which::One(id) => Some(id),
        Which::None => Some(i64::MIN),
    })?;
    let text = match &gone[..] {
        [] => {
            let id = strip(&asked.id);
            let (text, spoken) = if matches!(which, Which::All) {
                ("nothing", "nothing_spoken")
            } else {
                ("unknown", "unknown_spoken")
            };
            return Ok(Said {
                text: said(text, &[("id", id)]),
                spoken: said(spoken, &[("id", id)]),
                is_failed: true,
                is_models: false,
            });
        }
        [job] => about("cancelled", job, ""),
        all => said("cancelled_all", &[("count", &all.len().to_string())]),
    };
    Ok(Said {
        spoken: text.clone(),
        text,
        is_failed: false,
        is_models: gone.len() == 1 && is_models(gone.iter()),
    })
}

/// What adding a job does, for the refusals and the list of what was done.
fn add_summary(args: &Value, is_users: bool, now: &Now<'_>) -> String {
    let job = Asked::deserialize(args).ok();
    let job = job.and_then(|asked| plan(&asked, now.epoch, 0, now.zone).ok());
    let when = job.map_or_else(String::new, |job| format!(" {}", now.due(&job)));
    let text = one_line(args["text"].as_str().unwrap_or_default());
    let name = if args.get("action").is_none_or(|action| action == "remind") {
        "will_remind"
    } else {
        "will_do"
    };
    let whose = if is_users { "your" } else { "the" };
    said(name, &[("when", &when), ("text", &text), ("whose", whose)])
}

fn cancel_summary(asked: &Cancel, store: &mut Store<'_>) -> String {
    let id = strip(&asked.id).to_lowercase();
    if id == "all" {
        return said("will_cancel_all", &[]);
    }
    let (jobs, results) = store.listing().unwrap_or_default();
    let held = results.iter().filter(|ran| ran.outcome == Outcome::Due);
    let mut all = jobs.iter().chain(held.map(|ran| &ran.job));
    all.find(|job| job.id.to_string() == id).map_or_else(
        || said("will_cancel_unknown", &[("id", &id)]),
        |job| about("will_cancel", job, ""),
    )
}
