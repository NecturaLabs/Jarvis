//! What the tools and the voice service get, step by step, for the stories that Python tells too
//! (`contracts/cases/schedule.json`, `tests/schedule_story.py`).

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    collections::HashMap,
    fs::{self, Permissions},
    os::unix::fs::PermissionsExt as _,
    path::{Path, PathBuf},
    time::Duration,
};

use jarvis_schedule::tools::call;
use jarvis_system::{folder::Private, until::Until};
use jiff::{Timestamp, tz::TimeZone};
use serde_json::{Value, json};

fn epoch(moment: &Value) -> f64 {
    let moment: Timestamp = moment.as_str().unwrap().parse().unwrap();
    moment.as_duration().as_secs_f64()
}

/// The user's own request.
fn owner() -> Value {
    json!({"foreign": false, "scheduled": false, "overlap": false, "outside": []})
}

struct Story {
    file: PathBuf,
    given: HashMap<i64, Value>,
}

impl Story {
    /// Does one call, with the answer or why there is none.
    fn ask(&self, name: &str, args: Value, step: &Value) -> Result<Value, Value> {
        let mut caller = owner();
        for (what, value) in step["by"].as_object().into_iter().flatten() {
            caller[what] = value.clone();
        }
        let setting = json!({
            "file": self.file,
            "until": Until::after(Duration::from_secs(5)),
            "now": epoch(&step["at"]),
            "twelve_hour": true,
            "voice": step.get("voice").is_none_or(|voice| voice == true),
            "caller": caller,
        });
        let zone = TimeZone::get("Europe/London").unwrap();
        let mut answer = call(name, args, setting, &zone).unwrap();
        match answer.get_mut("failed") {
            Some(why) => Err(why.take()),
            None => Ok(answer["done"].take()),
        }
    }

    fn step(&mut self, step: &Value) -> Result<Value, Value> {
        let id = json!({"id": step["id"]});
        let job = || self.given[&step["job"].as_i64().unwrap()].clone();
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
                let since = step.get("since").map(epoch);
                let taken = self.ask("schedule_take", json!({"since": since}), step)?;
                let due = taken["due"].as_array().unwrap().iter();
                let due = due.map(|due| {
                    let id = due["job"]["id"].as_i64().unwrap();
                    self.given.insert(id, due["job"].clone());
                    json!(format!("{id} {}", due["late_s"].as_f64().unwrap()))
                });
                Ok(due.collect())
            }
            "begin" => self
                .ask("schedule_begin", json!({"job": job()}), step)
                .map(|said| said["begun"].clone()),
            _ => {
                let args = json!({"job": job(), "outcome": step["outcome"]});
                self.ask("schedule_note", args, step).map(|_| Value::Null)
            }
        }
    }

    /// The numbers of the jobs in the file, and what became of each, as the stories write it.
    fn kept(&self) -> String {
        let kept: Value = serde_json::from_str(&fs::read_to_string(&self.file).unwrap()).unwrap();
        let mut jobs = kept["jobs"].as_array().unwrap().clone();
        jobs.sort_by(|one, other| {
            let next = |job: &Value| job["next"].as_f64().unwrap();
            next(one).total_cmp(&next(other))
        });
        let jobs: Vec<_> = jobs.iter().map(|job| job["id"].to_string()).collect();
        let ran = kept["results"].as_array().unwrap().iter();
        let ran =
            ran.map(|ran| format!("{} {}", ran["job"]["id"], ran["outcome"].as_str().unwrap()));
        format!(
            "{} | {}",
            jobs.join(", "),
            ran.collect::<Vec<_>>().join(", ")
        )
    }
}

fn put(file: &Path, step: &Value) {
    fs::create_dir_all(file.parent().unwrap()).unwrap();
    fs::write(file, step["file"].as_str().unwrap()).unwrap();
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
            given: HashMap::new(),
        };
        let mut is_ours = false;
        for step in case["steps"].as_array().unwrap() {
            let told = format!("{}: {} {}", case["about"], step["do"], step["at"]);
            if step.get("file").is_some() {
                put(&story.file, step);
            }
            let before = fs::read(&story.file).ok();
            match story.step(step) {
                Ok(done) => assert_eq!(done, step["done"], "{told}"),
                Err(why) => assert_eq!(why, step["failed"], "{told}"),
            }
            let after = fs::read(&story.file).ok();
            is_ours |= before != after;
            if step["kept"].is_null() {
                assert_eq!(before, after, "{told}");
            } else if is_ours && after.is_some() {
                assert_eq!(story.kept(), step["kept"], "{told}");
            }
        }
    }
}

/// A call as Python makes it, for a job that is due at once.
fn setting(file: &Path, seconds: u64) -> Value {
    json!({
        "file": file,
        "until": Until::after(Duration::from_secs(seconds)),
        "now": 1_800_000_000.0,
        "caller": owner(),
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
