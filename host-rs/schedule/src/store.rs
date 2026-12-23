//! The file of jobs, which Python reads and changes too (`jarvis_host/schedule.py`).
//!
//! Every look at it holds its lock, and what is decided is written before the lock is let go. So a job
//! that came due is given out once, whoever asks and in whichever language.

use std::{collections::HashSet, os::unix::fs::MetadataExt as _, path::Path};

use jarvis_system::{
    state::{Lock, State, Unread},
    until::Until,
};
use jiff::tz::TimeZone;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use crate::{
    facts::{FACTS, said, unread},
    job::{Due, Job},
    times::{Asked, following, plan},
};

const VERSION: u64 = 1;

/// How a job's latest run went.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    /// It was given out, and nothing more is known yet.
    Due,
    Missed,
    Started,
    Completed,
    Stopped,
    /// From when the user could still say no.
    Declined,
    Failed,
    Cancelled,
}

impl Outcome {
    /// Its name in the contract.
    pub fn name(self) -> &'static str {
        match self {
            Self::Due => "due",
            Self::Missed => "missed",
            Self::Started => "started",
            Self::Completed => "completed",
            Self::Stopped => "stopped",
            Self::Declined => "declined",
            Self::Failed => "failed",
            Self::Cancelled => "cancelled",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct Ran {
    pub job: Job,
    pub outcome: Outcome,
    /// When that was noted, in seconds since 1970.
    pub at: f64,
}

impl Ran {
    /// A result as the file holds it, or nothing for what is none.
    fn read(entry: &Value) -> Option<Self> {
        Some(Self {
            job: Job::read(&entry["job"])?,
            outcome: Outcome::deserialize(&entry["outcome"]).ok()?,
            at: entry["at"].as_f64()?,
        })
    }
}

/// The file as it is written. The order is Python's.
#[derive(Serialize)]
struct Kept<'a> {
    next_id: i64,
    jobs: &'a [Job],
    results: Vec<&'a Ran>,
    version: u64,
}

/// Why nothing was changed, in words for the model.
#[derive(Debug, PartialEq, Eq)]
pub struct No(pub String);

fn no<T>(why: &str) -> Result<T, No> {
    Err(No(format!("{}.", unread(why))))
}

/// Which file it was that was read: its number, its time and its size.
pub type Stamp = (u64, i128, u64);

/// What came due, and what the caller looks at to know when to ask again.
#[derive(Debug, Serialize)]
pub struct Taken {
    pub due: Vec<Due>,
    pub soonest: Option<f64>,
    pub stamp: Option<Stamp>,
}

pub struct Store<'a> {
    pub path: &'a Path,
    /// Until when it may wait for the lock, and still change something.
    pub until: Until,
    /// The time in seconds since 1970. It is asked for with the lock held.
    pub clock: &'a dyn Fn() -> f64,
}

/// The jobs, for as long as the lock is held.
struct Open<'a> {
    store: &'a Store<'a>,
    file: State<'a>,
    now: f64,
    free: i64,
    jobs: Vec<Job>,
    /// The newest first, where two are of the same time.
    results: Vec<Ran>,
    /// Why the file must stay as it is.
    unread: Option<&'static str>,
    _lock: Lock,
}

impl Store<'_> {
    fn open(&self) -> Result<Open<'_>, No> {
        let file = State {
            path: self.path,
            version: VERSION,
        };
        let lock = match file.lock(self.until) {
            Ok(Some(lock)) => lock,
            Ok(None) => return no("busy"),
            Err(_) => return no("unreadable"),
        };
        let (state, unread) = match file.read() {
            Ok(state) => (state.unwrap_or_default(), None),
            Err(Unread::Newer) => (Map::new(), Some("newer")),
            Err(Unread::Unreadable(_)) => (Map::new(), Some("unreadable")),
        };
        let rows = |name: &str| {
            state
                .get(name)
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
        };
        let jobs: Vec<_> = rows("jobs").filter_map(Job::read).collect();
        let next = state.get("next_id").and_then(Value::as_i64).unwrap_or(1);
        Ok(Open {
            store: self,
            file,
            now: (self.clock)(),
            free: jobs.iter().map(|job| job.id + 1).fold(next, i64::max),
            results: rows("results").filter_map(Ran::read).collect(),
            jobs,
            unread,
            _lock: lock,
        })
    }

    /// Adds the job that was asked for.
    ///
    /// # Errors
    ///
    /// There are too many, it is for no time to come, or the file cannot be used.
    pub fn add(
        &self,
        asked: &Asked,
        zone: &TimeZone,
        foreign: bool,
        outside: &[String],
    ) -> Result<Job, No> {
        let mut open = self.open()?;
        let most = FACTS.limits.jobs;
        if open.jobs.len() >= most {
            return Err(No(said("full", &[("count", &most.to_string())])));
        }
        let planned = plan(asked, open.now, open.free, zone);
        let mut job = planned.map_err(|wrong| No(said("again", &[("why", &wrong.0)])))?;
        job.foreign = foreign;
        job.outside = origins(outside.iter().map(String::as_str));
        open.jobs.push(job.clone());
        open.free += 1;
        open.write()?;
        Ok(job)
    }

    /// Every job, the soonest first, and what is kept of how each ran.
    ///
    /// # Errors
    ///
    /// The file cannot be read, so nobody knows which there are.
    pub fn listing(&self) -> Result<(Vec<Job>, Vec<Ran>), No> {
        let open = self.open()?;
        if let Some(why) = open.unread {
            return no(why);
        }
        let results = open.told(|_| true).into_iter().cloned().collect();
        let mut jobs = open.jobs;
        jobs.sort_by(|one, other| one.next.total_cmp(&other.next));
        Ok((jobs, results))
    }

    /// Removes the job with that number, or every one, and gives what was removed. One that was given out
    /// and did not begin counts too, and does not begin then.
    ///
    /// # Errors
    ///
    /// The file cannot be read or not be written.
    pub fn cancel(&self, id: Option<i64>) -> Result<Vec<Job>, No> {
        let mut open = self.open()?;
        if let Some(why) = open.unread {
            return no(why);
        }
        let is_meant = |job: &Job| id.is_none_or(|id| job.id == id);
        let held: Vec<Job> = open
            .latest()
            .into_iter()
            .filter(|ran| ran.outcome == Outcome::Due && is_meant(&ran.job))
            .map(|ran| ran.job.clone())
            .collect();
        let (mut gone, left): (Vec<_>, _) = open.jobs.drain(..).partition(is_meant);
        open.jobs = left;
        if gone.is_empty() && held.is_empty() {
            return Ok(gone);
        }
        let numbers: HashSet<_> = gone.iter().map(|job| job.id).collect();
        open.tell(&held, Outcome::Cancelled);
        open.results
            .retain(|ran| ran.outcome == Outcome::Cancelled || !numbers.contains(&ran.job.id));
        open.write()?;
        gone.extend(held.into_iter().filter(|job| !numbers.contains(&job.id)));
        Ok(gone)
    }

    /// Gives out the jobs whose time came. Each has moved on to its next time or is gone by then.
    ///
    /// `since`: when the caller asked before and heard nothing. What was given out from then on and has not
    /// begun is given once more.
    ///
    /// # Errors
    ///
    /// Nothing was given out: the file is held, or cannot be written.
    pub fn take(&self, zone: &TimeZone, since: Option<f64>) -> Result<Taken, No> {
        let mut open = self.open()?;
        let now = open.now;
        let (mut due, mut kept) = (Vec::new(), Vec::new());
        for job in open.jobs.drain(..) {
            if job.next > now {
                kept.push(job);
                continue;
            }
            if let Some(next) = following(&job, now, zone) {
                kept.push(Job {
                    next,
                    ..job.clone()
                });
            }
            due.push(job);
        }
        open.jobs = kept;
        let is_lost = |ran: &&Ran| {
            ran.outcome == Outcome::Due
                && since.is_some_and(|since| ran.at >= since)
                && due.iter().all(|job| job.id != ran.job.id)
        };
        let mut given: Vec<Job> = open
            .latest()
            .into_iter()
            .filter(is_lost)
            .map(|ran| ran.job.clone())
            .collect();
        if !due.is_empty() {
            open.tell(&due, Outcome::Due);
            open.write()?;
        }
        given.extend(due);
        given.sort_by(|one, other| one.next.total_cmp(&other.next));
        let late = |job: Job| Due {
            late_s: now - job.next,
            job,
        };
        Ok(Taken {
            due: given.into_iter().map(late).collect(),
            soonest: open.jobs.iter().map(|job| job.next).min_by(f64::total_cmp),
            stamp: stamp(self.path),
        })
    }

    /// Notes that a job begins, or says that it may not. It may only while nothing but its being given out
    /// is known of it: nobody cancelled it, and nobody began it. Nothing: so much came after it that what
    /// was known is gone. It may have run, and is noted as missed.
    ///
    /// # Errors
    ///
    /// The file cannot be read or not be written.
    pub fn begin(&self, job: &Job) -> Result<Option<bool>, No> {
        let mut open = self.open()?;
        let latest = open.latest().into_iter().find(|ran| ran.job.id == job.id);
        let latest = latest.map(|ran| ran.outcome);
        if latest.is_some_and(|outcome| outcome != Outcome::Due) {
            return Ok(Some(false));
        }
        let outcome = if latest.is_some() {
            Outcome::Started
        } else {
            Outcome::Missed
        };
        open.tell(std::slice::from_ref(job), outcome);
        open.write()?;
        Ok(latest.map(|_| true))
    }

    /// Keeps how a job's run went.
    ///
    /// # Errors
    ///
    /// The file cannot be read or not be written.
    pub fn note(&self, job: &Job, outcome: Outcome) -> Result<(), No> {
        let mut open = self.open()?;
        open.tell(std::slice::from_ref(job), outcome);
        open.write()
    }
}

impl Open<'_> {
    /// Each job's latest result, the newest first.
    fn latest(&self) -> Vec<&Ran> {
        let mut results: Vec<_> = self.results.iter().collect();
        results.sort_by(|one, other| other.at.total_cmp(&one.at));
        let mut seen = HashSet::new();
        results.retain(|ran| seen.insert(ran.job.id));
        results
    }

    /// Makes this the latest result of each job, also when the clock was set back since.
    fn tell(&mut self, jobs: &[Job], outcome: Outcome) {
        let latest = self.latest();
        let mut new: Vec<_> = jobs
            .iter()
            .map(|job| Ran {
                job: job.clone(),
                outcome,
                at: latest
                    .iter()
                    .find(|ran| ran.job.id == job.id)
                    .map_or(self.now, |ran| ran.at.max(self.now)),
            })
            .collect();
        new.append(&mut self.results);
        self.results = new;
    }

    /// What is worth keeping of the results, the newest first. That a job came due is always kept: only
    /// with it may the job begin.
    fn kept(&self) -> Vec<&Ran> {
        let told = self.told(|ran| ran.outcome != Outcome::Due);
        let told: HashSet<_> = told.iter().map(|ran| ran.job.id).collect();
        let mut results = self.latest();
        results.retain(|ran| ran.outcome == Outcome::Due || told.contains(&ran.job.id));
        results
    }

    /// The results worth telling of, among those that count: of the jobs that are listed, and for a
    /// while of others.
    fn told(&self, counts: impl Fn(&Ran) -> bool) -> Vec<&Ran> {
        let limits = &FACTS.limits;
        let listed: HashSet<_> = self.jobs.iter().map(|job| job.id).collect();
        let is_kept =
            |ran: &Ran| listed.contains(&ran.job.id) || self.now - ran.at < limits.result_keep_s;
        let mut results = self.latest();
        results.retain(|ran| counts(ran) && is_kept(ran));
        results.truncate(limits.results);
        results
    }

    fn write(&self) -> Result<(), No> {
        if let Some(why) = self.unread {
            return no(why);
        }
        if self.store.until.is_over() {
            return no("busy");
        }
        let kept = Kept {
            next_id: self.free,
            jobs: &self.jobs,
            results: self.kept(),
            version: VERSION,
        };
        self.file.write(&kept).or_else(|_| no("unwritten"))
    }
}

/// Where the text of others came from, as a job keeps it: short names, each once.
pub(crate) fn origins<'a>(all: impl Iterator<Item = &'a str>) -> Vec<String> {
    let is_name = |name: &&str| (1..=FACTS.limits.origin).contains(&name.chars().count());
    let mut names: Vec<_> = all.filter(is_name).map(str::to_owned).collect();
    names.sort();
    names.dedup();
    names
}

fn stamp(path: &Path) -> Option<Stamp> {
    let found = std::fs::metadata(path).ok()?;
    let time = i128::from(found.mtime()) * 1_000_000_000 + i128::from(found.mtime_nsec());
    Some((found.ino(), time, found.size()))
}
