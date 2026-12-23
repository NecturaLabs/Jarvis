//! The file of jobs, which the voice service and the tools both have changed (`jarvis_host/schedule.py`).
//!
//! Every look at it holds its lock, and what is decided is written before the lock is let go. So a job
//! that came due is given out once, whoever asks and in whichever language.

use std::{collections::HashSet, fs, os::unix::fs::MetadataExt as _, path::Path, time::Duration};

use jarvis_program::{log::Level, request};
use jarvis_system::{
    state::{Lock, State, Unread},
    until::Until,
};
use jiff::tz::TimeZone;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::{
    facts::{FACTS, due, said, unread},
    job::{Action, Due, Job, Repeat},
    memory::Memory,
    times::{self, Asked, following, plan},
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

/// Why nothing was changed.
#[derive(Debug, PartialEq, Eq)]
pub enum No {
    /// Another program holds the file, or it is too late to change it.
    Busy,
    /// In words for the model.
    Said(String),
}

fn no<T>(why: &str) -> Result<T, No> {
    Err(No::Said(format!("{}.", unread(why))))
}

/// Which file it was that was read: its number, its time, its size, and when it was last changed in any way,
/// such as who may read it.
pub type Stamp = (u64, i128, u64, i128);

/// What came due, and what the caller looks at to know when to ask again.
#[derive(Debug, Default, Serialize)]
pub struct Taken {
    pub due: Vec<Due>,
    /// Whether the file was looked at. Not when somebody has just set the clock: it may be wrong for this one
    /// look, and the time since the look before cannot be laid onto it.
    pub looked: bool,
    /// Why nobody knows which jobs there are, in words for the model.
    pub unread: Option<String>,
    pub soonest: Option<f64>,
    pub stamp: Option<Stamp>,
}

pub struct Store<'a> {
    pub path: &'a Path,
    /// How long it waits for the lock.
    pub wait: Duration,
    /// Until when it may still change something.
    pub until: Until,
    /// The time in seconds since 1970. It is asked for with the lock held.
    pub clock: &'a dyn Fn() -> f64,
    /// The seconds of a clock that nobody sets and that goes on while the PC sleeps.
    pub steady: f64,
    pub memory: Memory,
}

/// The jobs, for as long as the lock is held.
struct Open<'a> {
    file: State<'a>,
    until: Until,
    memory: &'a mut Memory,
    now: f64,
    free: i64,
    jobs: Vec<Job>,
    /// The newest first, where two are of the same time.
    results: Vec<Ran>,
    /// How many entries of the file could not be used.
    damaged: usize,
    /// Why the file must stay as it is.
    unread: Option<&'static str>,
    _lock: Lock,
}

impl Store<'_> {
    fn open(&mut self) -> Result<Open<'_>, No> {
        let file = State {
            path: self.path,
            version: VERSION,
        };
        let wait = self.wait.min(self.until.left());
        let lock = match file.lock(Until::after(wait)) {
            Ok(Some(lock)) => lock,
            Ok(None) => return Err(No::Busy),
            Err(_) => return no("unreadable"),
        };
        let mut open = Open {
            file,
            until: self.until,
            now: (self.clock)(),
            memory: &mut self.memory,
            free: 1,
            jobs: Vec::new(),
            results: Vec::new(),
            damaged: 0,
            unread: None,
            _lock: lock,
        };
        open.read();
        if open.memory.lost && open.unread.is_none() {
            // A reminder that is due now, so it is said once, whichever program found it.
            open.jobs.push(Job {
                id: open.free,
                action: Action::Remind,
                text: due("damaged", &[]),
                repeat: Repeat::None,
                at: String::new(),
                days: Vec::new(),
                every: 0,
                next: open.now,
                foreign: false,
                outside: Vec::new(),
            });
            open.free += 1;
            open.write()?;
            open.memory.lost = false;
        }
        Ok(open)
    }

    /// Adds the job that was asked for.
    ///
    /// # Errors
    ///
    /// There are too many, it is for no time to come, or the file cannot be used.
    pub fn add(
        &mut self,
        asked: &Asked,
        zone: &TimeZone,
        foreign: bool,
        outside: &[String],
    ) -> Result<Job, No> {
        let mut open = self.open()?;
        let most = FACTS.limits.jobs;
        if open.jobs.len() >= most {
            return Err(No::Said(said("full", &[("count", &most.to_string())])));
        }
        let planned = plan(asked, open.now, open.free, zone);
        let mut job = planned.map_err(|wrong| No::Said(said("again", &[("why", &wrong.0)])))?;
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
    pub fn listing(&mut self) -> Result<(Vec<Job>, Vec<Ran>), No> {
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
    pub fn cancel(&mut self, id: Option<i64>) -> Result<Vec<Job>, No> {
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
    /// The first look also gives what an earlier service took and did not end: what it held is still to be
    /// done, and what it began is only to be told of ([`Store::begin`]). Until then such a job is not given
    /// again. What an answer had that never arrived is given again.
    ///
    /// # Errors
    ///
    /// Nothing was given out: the file is held, or cannot be written.
    pub fn take(&mut self, zone: &TimeZone) -> Result<Taken, No> {
        let (now, steady) = ((self.clock)(), self.steady);
        let apart = now - steady;
        let before = self.memory.apart.replace(apart);
        if before.is_some_and(|before| (apart - before).abs() >= FACTS.limits.poll_s) {
            return Ok(Taken::default());
        }
        let path = self.path;
        let mut open = self.open()?;
        let latest: Vec<Ran> = open.latest().into_iter().cloned().collect();
        let with = |outcomes: &[Outcome]| -> Vec<Job> {
            let ran = latest.iter().filter(|ran| outcomes.contains(&ran.outcome));
            ran.map(|ran| ran.job.clone()).collect()
        };
        let mut given = Vec::new();
        if open.memory.first {
            open.memory.left = with(&[Outcome::Started]);
            given = with(&[Outcome::Due, Outcome::Started]);
        } else if open.memory.unheard {
            given = with(&[Outcome::Due]);
        }
        let (due, kept) = open.moved_on(now, steady, &latest, zone);
        if !due.is_empty() {
            // Each is noted in the write that takes it, so the next service still gives one that this one did
            // not begin, and one that is held back can still be cancelled.
            open.tell(&due, Outcome::Due);
        }
        let jobs: Vec<_> = kept.iter().map(|(job, _)| job.clone()).collect();
        // A job can be taken and its next time stay the same, after a clock that was ahead.
        let is_new = !due.is_empty() || jobs != open.jobs;
        open.jobs = jobs;
        let to_note = !open.memory.unnoted.is_empty() || open.damaged > 0;
        if is_new || to_note && open.unread.is_none() {
            open.write()?;
        }
        if open.unread.is_none() {
            let looked = |job: &Job| {
                let left = open.memory.is_left(job.id);
                left.then(|| open.memory.looked_at(job)).flatten()
            };
            let all = kept.iter().map(|(job, _)| job);
            let looked_at = all.map(|job| (job.clone(), looked(job).unwrap_or(steady)));
            open.memory.looked_at = looked_at.collect();
            (open.memory.first, open.memory.unheard) = (false, false);
        }
        given.retain(|job| due.iter().all(|taken| taken.id != job.id));
        given.splice(0..0, due);
        given.sort_by(|one, other| one.next.total_cmp(&other.next));
        let late = |job: Job| Due {
            late_s: now - job.next,
            job,
        };
        let coming = kept.iter().filter(|(job, _)| !open.memory.is_left(job.id));
        Ok(Taken {
            due: given.into_iter().map(late).collect(),
            looked: true,
            unread: open.unread.map(|why| format!("{}.", unread(why))),
            soonest: coming.map(|(_, at)| *at).min_by(f64::total_cmp),
            stamp: stamp(path),
        })
    }

    /// Notes that a job begins, or says that it may not. It may only while its latest result is that it was
    /// given out: nobody cancelled it, nobody began it, and it did not come due again since. Nothing: nobody
    /// knows whether it ran, so it is told of and never done. An earlier service began it and never ended it,
    /// or the file was damaged or removed meanwhile. Another job may have its number then, and what is known
    /// of that one stays.
    ///
    /// # Errors
    ///
    /// The file cannot be read or not be written. The job is told of then, too, and the next write notes it.
    /// But a file that is busy was not changed, and the job is still to be done.
    pub fn begin(&mut self, job: &Job) -> Result<Option<bool>, No> {
        let was_left = self.memory.left.contains(job);
        let begun = self.begin_now(job, was_left);
        if begun == Err(No::Busy) {
            return begun;
        }
        self.memory.left.retain(|left| left.id != job.id);
        if begun.is_err() {
            self.memory.unnoted.push(job.clone());
        }
        begun
    }

    fn begin_now(&mut self, job: &Job, was_left: bool) -> Result<Option<bool>, No> {
        let mut open = self.open()?;
        let latest = open.latest().into_iter().find(|ran| ran.job.id == job.id);
        let (outcome, begun) = match latest {
            Some(ran) if ran.job != *job => {
                return Ok(ran.job.is_same(job).then_some(false));
            }
            Some(ran) if ran.outcome == Outcome::Due => (Outcome::Started, Some(true)),
            None => (Outcome::Missed, None),
            // A time that was missed may come again.
            Some(ran) if was_left && ran.outcome == Outcome::Started => (Outcome::Stopped, None),
            Some(_) => return Ok(Some(false)),
        };
        open.tell(std::slice::from_ref(job), outcome);
        open.write()?;
        Ok(begun)
    }

    /// Keeps how a job's run went. Not when something is known of another job with its number, or of another
    /// time of it: that one may still have to run.
    ///
    /// # Errors
    ///
    /// The file cannot be read or not be written.
    pub fn note(&mut self, job: &Job, outcome: Outcome) -> Result<(), No> {
        let mut open = self.open()?;
        let mut latest = open.latest().into_iter();
        if latest.any(|ran| ran.job.id == job.id && ran.job != *job) {
            return Ok(());
        }
        open.tell(std::slice::from_ref(job), outcome);
        open.write()
    }
}

impl Open<'_> {
    /// Reads the file, if it can be used. A damaged one is set aside.
    fn read(&mut self) {
        let was_there = fs::symlink_metadata(self.file.path).is_ok();
        let mut state = match self.file.read() {
            Ok(state) => state,
            Err(Unread::Newer) => return self.unread = Some("newer"),
            Err(Unread::Unreadable(_)) => return self.unread = Some("unreadable"),
        };
        if state
            .as_ref()
            .is_some_and(|state| !state.get("jobs").is_some_and(Value::is_array))
        {
            if self.file.set_aside().is_err() {
                return self.unread = Some("unreadable");
            }
            state = None;
        }
        let Some(state) = state else {
            let is_gone = was_there && fs::symlink_metadata(self.file.path).is_err();
            self.memory.lost |= is_gone;
            return;
        };
        self.jobs = self.entries(state.get("jobs"), Job::read);
        self.results = self.entries(state.get("results"), Ran::read);
        self.note_told();
        let next = state.get("next_id").and_then(Value::as_i64).unwrap_or(1);
        self.free = self.jobs.iter().map(|job| job.id + 1).fold(next, i64::max);
    }

    /// What `read` makes of each entry of a list in the file. The damaged ones are counted, and what is no
    /// list is one.
    fn entries<T>(&mut self, value: Option<&Value>, read: impl Fn(&Value) -> Option<T>) -> Vec<T> {
        let Some(value) = value else {
            return Vec::new();
        };
        let listed = value
            .as_array()
            .map_or(std::slice::from_ref(value), |all| all);
        let entries: Vec<_> = listed.iter().filter_map(read).collect();
        self.damaged += listed.len() - entries.len();
        entries
    }

    /// Notes the jobs that were told of and not done, where the file still says otherwise.
    fn note_told(&mut self) {
        let latest = self.latest();
        let is_open = |job: &&Job| {
            let ran = latest.iter().find(|ran| ran.job.id == job.id);
            ran.is_some_and(|ran| {
                ran.job == **job && matches!(ran.outcome, Outcome::Due | Outcome::Started)
            })
        };
        let told: Vec<_> = self
            .memory
            .unnoted
            .iter()
            .filter(is_open)
            .cloned()
            .collect();
        self.tell(&told, Outcome::Stopped);
    }

    /// The jobs that are due, each at the latest of its times that passed, and those that are kept, with when
    /// each comes. That can be sooner than it says: a clock that was ahead may have set its next time too far
    /// off, so a time that came since the last look that knew the job counts, too. How long ago that was, the
    /// steady clock says. The job is not changed for it, as the clock of the moment may be the wrong one.
    fn moved_on(
        &self,
        now: f64,
        steady: f64,
        latest: &[Ran],
        zone: &TimeZone,
    ) -> (Vec<Job>, Vec<(Job, f64)>) {
        let (mut due, mut kept) = (Vec::new(), Vec::<(Job, f64)>::new());
        let mut seen: Vec<&Job> = Vec::new();
        for job in &self.jobs {
            if seen.contains(&job) {
                continue;
            }
            seen.push(job);
            let ran = latest.iter().find(|ran| ran.job.id == job.id);
            let ran = ran.map(|ran| (&ran.job, ran.outcome == Outcome::Missed));
            let since = now - (steady - self.memory.looked_at(job).unwrap_or(steady));
            let at = times::next(job, since, ran, zone);
            if at > now || self.memory.is_left(job.id) {
                kept.push((job.clone(), at));
                continue;
            }
            let job = Job {
                next: times::latest(job, at, now, zone),
                ..job.clone()
            };
            if let Some(next) = following(&job, now, zone) {
                kept.push((
                    Job {
                        next,
                        ..job.clone()
                    },
                    next,
                ));
            }
            due.push(job);
        }
        (due, kept)
    }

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

    /// Saves the jobs, unless that would lose those of a file that could not be read.
    fn write(&mut self) -> Result<(), No> {
        if let Some(why) = self.unread {
            return no(why);
        }
        if self.until.is_over() {
            return Err(No::Busy);
        }
        let file = stamp(self.file.path).map(|stamp| (stamp.0, stamp.1));
        // It has a copy already when the write after that failed.
        if self.damaged > 0 && file != self.memory.copied && self.file.keep_copy().is_ok() {
            self.memory.copied = file;
            let message = "damaged entries were left out, and the file was kept";
            request::event(Level::Warning, "schedule.damaged", message).write();
        }
        let kept = Kept {
            next_id: self.free,
            jobs: &self.jobs,
            results: self.kept(),
            version: VERSION,
        };
        self.file.write(&kept).or_else(|_| no("unwritten"))?;
        self.memory.unnoted.clear();
        Ok(())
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
    let found = fs::symlink_metadata(path).ok()?;
    let nanos = |second: i64, part: i64| i128::from(second) * 1_000_000_000 + i128::from(part);
    let written = nanos(found.mtime(), found.mtime_nsec());
    let changed = nanos(found.ctime(), found.ctime_nsec());
    Some((found.ino(), written, found.size(), changed))
}
