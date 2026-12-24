//! One reminder or scheduled request.

use jarvis_tools_web::text::{cut, strip};
use serde::{Deserialize, Deserializer, Serialize, de::Error as _};
use serde_json::Value;

use crate::{
    facts::{FACTS, due},
    store::origins,
    times::{clock, written},
};

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    /// Jarvis says its words.
    #[default]
    Remind,
    /// Jarvis does what its words ask, as if the user had said them then.
    Do,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Repeat {
    #[default]
    None,
    Daily,
    Weekdays,
    Weekends,
    Weekly,
    /// Every so many minutes.
    Every,
}

impl Repeat {
    /// Its name in the contract.
    pub fn name(self) -> &'static str {
        match self {
            Self::None => "none",
            Self::Daily => "daily",
            Self::Weekdays => "weekdays",
            Self::Weekends => "weekends",
            Self::Weekly => "weekly",
            Self::Every => "every",
        }
    }
}

/// The names of the fields are those of the file.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct Job {
    pub id: i64,
    pub action: Action,
    pub text: String,
    pub repeat: Repeat,
    /// The time of day that it repeats at, "07:30", or nothing.
    pub at: String,
    /// The weekdays that it repeats on, where 0 is Monday.
    pub days: Vec<u8>,
    /// The minutes between two of `Repeat::Every`, else 0.
    pub every: i64,
    /// When it is due, in seconds since 1970.
    pub next: f64,
    /// It was asked for in what the PC played.
    pub foreign: bool,
    /// Where the text of others came from that its request had seen. It counts when the job is due, too.
    pub outside: Vec<String>,
}

impl<'de> Deserialize<'de> for Job {
    fn deserialize<D: Deserializer<'de>>(from: D) -> Result<Self, D::Error> {
        Self::read(&Value::deserialize(from)?).ok_or_else(|| D::Error::custom("no job"))
    }
}

impl Job {
    /// Whether both are one job, of which each may be another time. Its number alone does not say so: a
    /// file that was damaged or removed counts from 1 again.
    pub fn is_same(&self, other: &Self) -> bool {
        let one = Self {
            next: if self.repeat == Repeat::None {
                self.next
            } else {
                other.next
            },
            ..self.clone()
        };
        one == *other
    }

    /// A job as the file holds it, or nothing for what is none.
    pub fn read(entry: &Value) -> Option<Self> {
        let repeat = Repeat::deserialize(&entry["repeat"]).ok()?;
        let days = entry["days"].as_array().into_iter().flatten();
        let days: Vec<_> = days
            .filter_map(|day| u8::try_from(day.as_u64()?).ok().filter(|day| *day < 7))
            .collect();
        let every = entry["every"].as_i64().unwrap_or(0);
        let has_days = !matches!(repeat, Repeat::None | Repeat::Every);
        if repeat == Repeat::Every && every < FACTS.limits.every_minutes_min
            || has_days && days.is_empty()
        {
            return None;
        }
        let at = if has_days {
            written(clock(strip(entry["at"].as_str()?))?)
        } else {
            String::new()
        };
        let outside = entry["outside"].as_array().into_iter().flatten();
        Some(Self {
            id: entry["id"].as_i64()?,
            action: Action::deserialize(&entry["action"]).ok()?,
            text: cut(entry["text"].as_str()?.to_owned(), FACTS.limits.text),
            repeat,
            at,
            days,
            every,
            next: entry["next"].as_f64()?,
            // One from before jobs kept these is the user's own.
            foreign: !matches!(entry.get("foreign"), None | Some(Value::Bool(false)))
                || !matches!(entry["outside"], Value::Null | Value::Array(_)),
            outside: origins(outside.filter_map(Value::as_str)),
        })
    }
}

/// A job whose time came.
#[derive(Debug, Serialize)]
pub struct Due {
    pub job: Job,
    pub late_s: f64,
}

impl Due {
    /// Whether it came too late to be done: the PC slept, or Jarvis did not run. A reminder is still worth
    /// saying hours later. A request is not: what was asked for at midnight is wrong at breakfast.
    pub fn is_missed(&self) -> bool {
        let is_told_late = self.job.action == Action::Remind && self.job.repeat == Repeat::None;
        let limits = &FACTS.limits;
        let limit = if is_told_late {
            limits.late_reminder_s
        } else {
            limits.late_s
        };
        self.late_s > limit
    }

    /// What Jarvis says for a reminder. `label`: how the words of one that is on time start.
    pub fn reminder(&self, label: &str) -> String {
        const MINUTE: f64 = 60.0;
        const HOUR: f64 = 3600.0;
        if self.late_s <= FACTS.limits.says_late_s {
            return format!("{label}{}", self.job.text);
        }
        let minutes = whole(self.late_s / MINUTE);
        let ago = if minutes < FACTS.limits.minutes_under {
            due("minutes", &[("count", &minutes.to_string())])
        } else {
            match whole(self.late_s / HOUR) {
                1 => due("hour", &[]),
                hours => due("hours", &[("count", &hours.to_string())]),
            }
        };
        due("late", &[("ago", &ago), ("text", &self.job.text)])
    }
}

/// The nearest whole number, and of two the even one.
#[expect(
    clippy::cast_possible_truncation,
    reason = "a number of minutes or seconds"
)]
pub fn whole(number: f64) -> i64 {
    number.round_ties_even() as i64
}

/// What Jarvis says of a request that came too late to be done.
pub fn missed(job: &Job) -> String {
    due("missed", &[("text", &job.text)])
}

/// What Jarvis says of a job that is not done, as nobody knows whether it was.
pub fn unsure(job: &Job) -> String {
    let what = match job.action {
        Action::Remind => "unsure_remind",
        Action::Do => "unsure_do",
    };
    due(what, &[("text", &job.text)])
}

/// The words that the agent is given for a request that is due.
pub fn request(job: &Job) -> String {
    due("request", &[("text", &job.text)])
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn marks_that_make_no_sense_are_not_the_users_own() {
        let whose = |more: Value| {
            let mut entry = json!({
                "id": 1, "action": "do", "text": "tea", "repeat": "none", "next": 5.0,
            });
            for (name, value) in more.as_object().unwrap() {
                entry[name] = value.clone();
            }
            Job::read(&entry).unwrap().foreign
        };
        for own in [
            json!({}),
            json!({"foreign": false, "outside": []}),
            json!({"foreign": false, "outside": ["web"]}),
        ] {
            assert!(!whose(own.clone()), "{own}");
        }
        for other in [
            json!({"foreign": 1}),
            json!({"foreign": null}),
            json!({"outside": "web"}),
            json!({"outside": {"web": true}}),
        ] {
            assert!(whose(other.clone()), "{other}");
        }
    }
}
