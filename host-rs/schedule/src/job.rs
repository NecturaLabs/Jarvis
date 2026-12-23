//! One reminder or scheduled request.

use serde::{Deserialize, Serialize};

use crate::facts::{FACTS, due};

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

/// A job whose time came.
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

/// The words that the agent is given for a request that is due.
pub fn request(job: &Job) -> String {
    due("request", &[("text", &job.text)])
}
