//! What the tools and the voice service get, step by step, for the stories that Python tells too
//! (`contracts/cases/schedule.json`, `tests/schedule_story.py`).

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    collections::HashMap,
    fs::{self, Permissions},
    os::unix::fs::{MetadataExt as _, PermissionsExt as _},
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

use jarvis_schedule::tools::call;
use jarvis_system::{folder::Private, state::State, until::Until};
use jiff::{SignedDuration, Timestamp, tz::TimeZone};
use serde_json::{Value, json};

const ZONE: &str = "Europe/London";

fn epoch(moment: &Value) -> f64 {
    let moment: Timestamp = moment.as_str().unwrap().parse().unwrap();
    moment.as_duration().as_secs_f64()
}

/// The user's own request.
fn owner() -> Value {
    json!({"foreign": false, "scheduled": false, "overlap": false, "outside": []})
}

/// What the voice service knows besides the file when it starts.
fn nothing_known() -> Value {
    json!({
        "first": true, "unheard": false, "apart": null, "lost": false, "copied": null,
        "left": [], "unnoted": [], "looked_at": [],
    })
}

struct Story {
    file: PathBuf,
    /// Python has it and sends it with each call, as the program keeps nothing.
    memory: Value,
    /// Each job as it was given out, every time.
    given: HashMap<i64, Vec<Value>>,
}

impl Story {
    /// Does one call, with the answer or why there is none.
    fn ask(&mut self, name: &str, args: Value, step: &Value) -> Result<Value, Value> {
        let mut caller = owner();
        for (what, value) in step["by"].as_object().into_iter().flatten() {
            caller[what] = value.clone();
        }
        let now = epoch(&step["at"]);
        let setting = json!({
            "file": self.file,
            "wait": 5,
            "until": Until::after(Duration::from_secs(5)),
            "now": now,
            "steady": now - step["ahead"].as_f64().unwrap_or(0.0),
            "twelve_hour": true,
            "voice": step.get("voice").is_none_or(|voice| voice == true),
            "caller": caller,
            "memory": self.memory,
        });
        let zone = TimeZone::get(ZONE).unwrap();
        let mut answer = call(name, args, setting, &zone).unwrap();
        self.memory = answer["memory"].take();
        match answer.get_mut("failed") {
            Some(why) => Err(why.take()),
            None => Ok(answer["done"].take()),
        }
    }

    fn step(&mut self, step: &Value) -> Result<Value, Value> {
        let id = json!({"id": step["id"]});
        let job = |given: &HashMap<i64, Vec<Value>>| {
            let back = if step["earlier"] == true { 1 } else { 0 };
            let given = &given[&step["job"].as_i64().unwrap()];
            given[given.len() - 1 - back].clone()
        };
        let tool = |mut said: Value| {
            let is_models = said["is_models"] == true;
            json!({
                "text": said["text"].take(),
                "spoken": said["spoken"].take(),
                "ok": said["is_failed"] == false,
                "origin": if is_models { "model" } else { "tool_status" },
            })
        };
        match step["do"].as_str().unwrap() {
            "start" => {
                self.memory = nothing_known();
                Ok(Value::Null)
            }
            "add" => self
                .ask("schedule_add", step["args"].clone(), step)
                .map(tool),
            "list" => self.ask("schedule_list", json!({}), step).map(tool),
            "cancel" => self.ask("schedule_cancel", id, step).map(tool),
            "add summary" => self
                .ask("schedule_add_summary", step["args"].clone(), step)
                .map(|said| said["text"].clone()),
            "cancel summary" => self
                .ask("schedule_cancel_summary", id, step)
                .map(|said| said["text"].clone()),
            "take" => {
                if step["unheard"] == true {
                    self.memory["unheard"] = json!(true);
                }
                let taken = self.ask("schedule_take", json!({}), step)?;
                let due = taken["due"].as_array().unwrap().iter();
                let due = due.map(|due| {
                    let id = due["job"]["id"].as_i64().unwrap();
                    self.given.entry(id).or_default().push(due["job"].clone());
                    json!(format!("{id} {}", due["late_s"].as_f64().unwrap()))
                });
                Ok(due.collect())
            }
            "begin" => {
                let args = json!({"job": job(&self.given)});
                self.ask("schedule_begin", args, step)
                    .map(|said| said["begun"].clone())
            }
            _ => {
                let args = json!({"job": job(&self.given), "outcome": step["outcome"]});
                self.ask("schedule_note", args, step).map(|_| Value::Null)
            }
        }
    }
}

/// Each job in the file and when it comes, and what became of each, as the stories write it.
fn kept(file: &[u8]) -> String {
    let kept: Value = serde_json::from_slice(file).unwrap();
    let zone = TimeZone::get(ZONE).unwrap();
    let jobs = kept["jobs"].as_array().unwrap().iter().map(|job| {
        let next = SignedDuration::from_secs_f64(job["next"].as_f64().unwrap());
        let next = Timestamp::from_duration(next).unwrap();
        let next = next
            .to_zoned_datetime(zone.clone())
            .strftime("%m-%d %H:%M:%S");
        format!("{} {next}", job["id"])
    });
    let ran = kept["results"].as_array().unwrap().iter();
    let ran = ran.map(|ran| format!("{} {}", ran["job"]["id"], ran["outcome"].as_str().unwrap()));
    let (jobs, ran): (Vec<_>, Vec<_>) = (jobs.collect(), ran.collect());
    format!("{} | {}", jobs.join(", "), ran.join(", "))
}

fn put(file: &Path, step: &Value) {
    fs::create_dir_all(file.parent().unwrap()).unwrap();
    if let Some(text) = step["file"].as_str() {
        fs::write(file, text).unwrap();
    }
    let mode = step["mode"].as_str().unwrap_or("600");
    let mode = u32::from_str_radix(mode, 8).unwrap();
    fs::set_permissions(file, Permissions::from_mode(mode)).unwrap();
}

#[test]
fn a_story_goes_as_told() {
    let cases: Value =
        serde_json::from_str(include_str!("../../../contracts/cases/schedule.json")).unwrap();
    for case in cases["stories"].as_array().unwrap() {
        let folder = Private::new(&std::env::temp_dir(), "jarvis-schedule-").unwrap();
        let mut story = Story {
            file: folder.path().join("state/schedule.json"),
            memory: nothing_known(),
            given: HashMap::new(),
        };
        for step in case["steps"].as_array().unwrap() {
            let told = format!("{}: {} {}", case["about"], step["do"], step["at"]);
            if step.get("file").or(step.get("mode")).is_some() {
                put(&story.file, step);
            }
            let read = |file: &Path| fs::read(file).unwrap_or_default();
            let before = read(&story.file);
            match story.step(step) {
                Ok(done) => assert_eq!(done, step["done"], "{told}"),
                // Python's own words for a file that it cannot write are only for the log.
                Err(why) => assert!(
                    step.get("failed")
                        .is_some_and(|said| said.is_null() || *said == why),
                    "{told}: {why}"
                ),
            }
            let after = read(&story.file);
            let line = (before != after).then(|| kept(&after));
            assert_eq!(json!(line), step["kept"], "{told}");
        }
    }
}

/// A call as Python makes it, for a job that is due at once.
fn setting(file: &Path, seconds: u64) -> Value {
    json!({
        "file": file,
        "wait": 5,
        "until": Until::after(Duration::from_secs(seconds)),
        "now": 1_800_000_000.0,
        "caller": owner(),
        "memory": nothing_known(),
    })
}

fn refused(args: Value, setting: Value) -> bool {
    call("schedule_add", args, setting, &TimeZone::UTC)
        .unwrap()
        .get("failed")
        .is_some()
}

#[test]
fn a_request_to_act_later_is_set_only_by_the_user() {
    let folder = Private::new(&std::env::temp_dir(), "jarvis-schedule-").unwrap();
    let file = folder.path().join("schedule.json");
    let act = json!({"text": "pay", "action": "do", "in_minutes": 5});
    let say = json!({"text": "pay", "in_minutes": 5});
    let from = |more: Value| {
        let mut setting = setting(&file, 5);
        for (name, value) in more.as_object().unwrap() {
            setting["caller"][name] = value.clone();
        }
        setting
    };
    for more in [
        json!({"foreign": true}),
        json!({"outside": ["web"], "overlap": true}),
        json!({"outside": ["web"], "scheduled": true}),
    ] {
        assert!(refused(act.clone(), from(more.clone())), "{more}");
        assert!(!refused(say.clone(), from(more.clone())), "{more}");
    }
    // Whose words they are counts again when the job is due.
    let kept: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
    let jobs = kept["jobs"].as_array().unwrap().iter();
    let whose: Vec<_> = jobs
        .map(|job| json!([job["foreign"], job["outside"]]))
        .collect();
    assert_eq!(
        json!(whose),
        json!([[true, []], [false, ["web"]], [false, ["web"]]])
    );
    let mut nobodys = setting(&file, 5);
    nobodys["caller"] = Value::Null;
    assert!(refused(act.clone(), nobodys));
    // Python's check of the words comes first for this one, and lets through what the user said.
    assert!(!refused(act.clone(), from(json!({"outside": ["web"]}))));
    assert!(!refused(act, from(json!({"overlap": true}))));
}

#[test]
fn nothing_is_changed_once_it_is_too_late_or_where_there_is_no_room() {
    let folder = Private::new(&std::env::temp_dir(), "jarvis-schedule-").unwrap();
    let file = folder.path().join("schedule.json");
    let args = json!({"text": "tea", "in_minutes": 5});
    let mut undated = setting(&file, 5);
    undated.as_object_mut().unwrap().remove("until");
    assert!(refused(args.clone(), undated));
    assert!(refused(args.clone(), setting(&file, 0)));
    assert!(!file.exists());
    for _ in 0..50 {
        assert!(!refused(args.clone(), setting(&file, 5)));
    }
    let full = fs::read(&file).unwrap();
    assert!(refused(args, setting(&file, 5)));
    assert_eq!(fs::read(&file).unwrap(), full);
}

#[test]
fn a_job_that_a_busy_file_keeps_from_beginning_is_still_to_be_done() {
    let folder = Private::new(&std::env::temp_dir(), "jarvis-schedule-").unwrap();
    let file = folder.path().join("schedule.json");
    let zone = TimeZone::UTC;
    let ask = |name: &str, args: Value, setting: &Value| {
        call(name, args, setting.clone(), &zone).unwrap()
    };
    let mut now = setting(&file, 60);
    let args = json!({"text": "pay", "action": "do", "in_seconds": 1});
    ask("schedule_add", args, &now);
    now["now"] = json!(1_800_000_001.0);
    let job = json!({"job": ask("schedule_take", json!({}), &now)["done"]["due"][0]["job"]});
    let begun = ask("schedule_begin", job.clone(), &now);
    assert_eq!(begun["done"]["begun"], true);
    // The next service: the job began, and nobody knows whether it was done.
    now["memory"] = ask("schedule_take", json!({}), &now)["memory"].clone();
    assert_eq!(now["memory"]["left"], json!([job["job"]]));

    let state = State {
        path: &file,
        version: 1,
    };
    let held = state.lock(Until::after(Duration::ZERO)).unwrap().unwrap();
    now["wait"] = json!(0.05);
    let began = Instant::now();
    let said = ask("schedule_begin", job.clone(), &now);
    assert!(began.elapsed() < Duration::from_secs(20), "it had a minute");
    assert_eq!(said["is_busy"], true, "{said}");
    assert_eq!(said["memory"], now["memory"]);
    drop(held);

    let said = ask("schedule_begin", job, &now);
    assert_eq!(said["done"], json!({"begun": null}));
    assert_eq!(said["memory"]["left"], json!([]));
}

#[test]
fn a_damaged_file_is_told_of_once_a_new_one_can_be_written() {
    let folder = Private::new(&std::env::temp_dir(), "jarvis-schedule-").unwrap();
    let file = folder.path().join("schedule.json");
    put(&file, &json!({"file": "not json"}));
    let mut late = setting(&file, 0);
    for _ in 0..2 {
        let said = call("schedule_take", json!({}), late.clone(), &TimeZone::UTC).unwrap();
        assert_eq!(said["is_busy"], true, "{said}");
        assert_eq!(said["memory"]["lost"], true, "{said}");
        assert_eq!(said["memory"]["first"], true, "{said}");
        late["memory"] = said["memory"].clone();
    }
    let mut now = setting(&file, 5);
    now["memory"] = late["memory"].take();
    let said = call("schedule_take", json!({}), now.clone(), &TimeZone::UTC).unwrap();
    let text = said["done"]["due"][0]["job"]["text"].as_str().unwrap();
    assert!(text.contains("were damaged"), "{said}");
    now["memory"] = said["memory"].clone();
    let said = call("schedule_take", json!({}), now, &TimeZone::UTC).unwrap();
    assert_eq!(said["done"]["due"], json!([]));
}

#[test]
fn a_file_with_a_damaged_entry_is_copied_once() {
    let folder = Private::new(&std::env::temp_dir(), "jarvis-schedule-").unwrap();
    let file = folder.path().join("schedule.json");
    let copies = || {
        let entries = fs::read_dir(folder.path()).unwrap();
        let names = entries.map(|entry| entry.unwrap().file_name().into_string().unwrap());
        names.filter(|name| name.contains(".bad-")).count()
    };
    let mut now = setting(&file, 5);
    // The write after the copy failed, so the entry is still there at the next look.
    for (is_copied, count) in [(true, 0), (false, 1)] {
        put(&file, &json!({"file": r#"{"jobs": [5], "results": []}"#}));
        let found = fs::metadata(&file).unwrap();
        let written = found.mtime() * 1_000_000_000 + found.mtime_nsec();
        let copied = json!([found.ino(), written]);
        now["memory"]["copied"] = if is_copied {
            copied.clone()
        } else {
            Value::Null
        };
        let said = call("schedule_take", json!({}), now.clone(), &TimeZone::UTC).unwrap();
        assert_eq!(said["memory"]["copied"], copied);
        assert_eq!(copies(), count);
    }
}
