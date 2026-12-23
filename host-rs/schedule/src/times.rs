//! When a job is due: first, as it was asked for, and next, once it was.

use jarvis_tools_web::text::{one_line, strip};
use jiff::{
    Span, Timestamp, ZonedDateTime,
    civil::{Date, Time},
    tz::TimeZone,
};
use serde::Deserialize;

use crate::{
    facts::{FACTS, wrong},
    job::{Action, Job, Repeat},
};

const MINUTE: f64 = 60.0;
const EVERY_DAY: [u8; 7] = [0, 1, 2, 3, 4, 5, 6];

/// What is wrong with a time that was asked for, in words for the model.
#[derive(Debug, PartialEq, Eq)]
pub struct Wrong(pub String);

fn is_wrong<T>(name: &str, with: &[(&str, &str)]) -> Result<T, Wrong> {
    Err(Wrong(wrong(name, with)))
}

/// What `schedule_add` is asked for. Python has compared it with the tool's description.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Asked {
    text: String,
    #[serde(default)]
    action: Action,
    in_seconds: Option<u32>,
    in_minutes: Option<u32>,
    #[serde(default)]
    at: String,
    #[serde(default)]
    day: String,
    #[serde(default)]
    repeat: Repeat,
    #[serde(default)]
    every_minutes: u32,
}

/// The days that a job may be asked for.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Day {
    Any,
    Today,
    Tomorrow,
    /// 0 is Monday.
    On(u8),
}

/// The local time of a moment.
pub fn local(epoch: f64, zone: &TimeZone) -> ZonedDateTime {
    #[expect(clippy::cast_possible_truncation, reason = "a time near now")]
    let micros = (epoch * 1e6).round_ties_even() as i64;
    let moment = Timestamp::from_microsecond(micros).unwrap_or(Timestamp::MAX);
    moment.to_zoned_datetime(zone.clone())
}

#[expect(clippy::cast_precision_loss, reason = "seconds since 1970")]
fn epoch(moment: &ZonedDateTime) -> f64 {
    moment.timestamp().as_second() as f64
}

/// That time of day on that date. One that a change of the clocks leaves out comes as much later, and one
/// that it brings twice is the first.
fn on(date: Date, at: Time, zone: &TimeZone) -> Option<ZonedDateTime> {
    zone.to_ambiguous_zoned_datetime(date.to_datetime(at))
        .compatible()
        .ok()
}

fn after(date: Date, days: i64) -> Option<Date> {
    date.checked_add(Span::new().days(days)).ok()
}

#[expect(clippy::cast_sign_loss, reason = "from 0 to 6")]
fn weekday(date: Date) -> u8 {
    date.weekday().to_monday_zero_offset() as u8
}

/// A time of day, "7:30" or "07:30".
pub(crate) fn clock(text: &str) -> Option<Time> {
    let (hour, minute) = text.split_once(':')?;
    let is_number = |part: &str| part.bytes().all(|byte| byte.is_ascii_digit());
    if !matches!(hour.len(), 1 | 2) || minute.len() != 2 || !is_number(hour) || !is_number(minute) {
        return None;
    }
    Time::new(hour.parse().ok()?, minute.parse().ok()?, 0, 0).ok()
}

/// "07:30".
pub(crate) fn written(at: Time) -> String {
    at.strftime("%H:%M").to_string()
}

/// The first such time of day on one of the days that is later than `now`.
fn next_on(days: &[u8], at: Time, now: f64, zone: &TimeZone) -> Option<f64> {
    let today = local(now, zone).date();
    let moments = (0..=7).filter_map(|ahead| on(after(today, ahead)?, at, zone));
    let mut fitting = moments.filter(|moment| days.contains(&weekday(moment.date())));
    fitting.find_map(|moment| Some(epoch(&moment)).filter(|&moment| moment > now))
}

/// When a job is due after `now`, or nothing for one that does not repeat.
pub fn following(job: &Job, now: f64, zone: &TimeZone) -> Option<f64> {
    let next = earliest(job, now, zone)?;
    Some(match job.repeat {
        // Its first time may be far off.
        Repeat::Every => next.max(job.next),
        _ => next,
    })
}

/// The first time of a repeating job after `now`, also when that is before `next`: a clock that was ahead
/// may have set that too far off.
pub fn earliest(job: &Job, now: f64, zone: &TimeZone) -> Option<f64> {
    match job.repeat {
        Repeat::None => None,
        Repeat::Every => {
            #[expect(clippy::cast_precision_loss, reason = "at most a day of minutes")]
            let step = job.every as f64 * MINUTE;
            Some(job.next + (steps(now - job.next, step) + 1.0) * step)
        }
        _ => next_on(&job.days, clock(&job.at)?, now, zone),
    }
}

/// The last time of a job up to `now`, of those from `at` on. It stands for them all.
pub fn latest(job: &Job, mut at: f64, now: f64, zone: &TimeZone) -> f64 {
    #[expect(clippy::cast_precision_loss, reason = "at most a day of minutes")]
    let step = job.every as f64 * MINUTE;
    match job.repeat {
        Repeat::None => {}
        Repeat::Every => at += steps(now - at, step) * step,
        _ => {
            while let Some(later) = earliest(job, at, zone).filter(|&later| later <= now) {
                at = later;
            }
        }
    }
    at
}

/// A job's first time after `after`, sooner than it says when a clock was ahead. `last`: what is known of
/// its number, the job of then and whether that time was missed. A time that is done does not come again,
/// but one that was missed does, as it may have been missed by that clock. The first time of
/// [`Repeat::Every`] may rightly be far off, so it changes only once it came.
pub fn next(job: &Job, after: f64, last: Option<(&Job, bool)>, zone: &TimeZone) -> f64 {
    let ran = last.filter(|(ran, _)| ran.is_same(job));
    if job.repeat == Repeat::Every && ran.is_none() {
        return job.next;
    }
    let Some(mut first) = earliest(job, after, zone) else {
        return job.next;
    };
    #[expect(clippy::float_cmp, reason = "it is the very same time or another one")]
    if ran.is_some_and(|(ran, is_missed)| ran.next == first && !is_missed) {
        first = earliest(job, first, zone).unwrap_or(first);
    }
    first.min(job.next)
}

/// How many whole steps fit, rounded down, also where a division would round up to the next.
fn steps(time: f64, step: f64) -> f64 {
    let rest = time.rem_euclid(step);
    ((time - rest) / step).round_ties_even()
}

impl Asked {
    fn day(&self) -> Result<Day, Wrong> {
        // The repeat sets the days, so a day beside it says nothing more.
        if !matches!(self.repeat, Repeat::None | Repeat::Weekly) {
            return Ok(Day::Any);
        }
        let day = caseless::default_case_fold_str(strip(&self.day));
        match &*day {
            "" => Ok(Day::Any),
            "today" => Ok(Day::Today),
            "tomorrow" => Ok(Day::Tomorrow),
            day => {
                let found = (0..).zip(&FACTS.days).find(|one| one.1 == day);
                found.map_or_else(|| is_wrong("day", &[]), |(number, _)| Ok(Day::On(number)))
            }
        }
    }

    fn clock(&self) -> Result<Option<Time>, Wrong> {
        if self.at.is_empty() {
            return Ok(None);
        }
        let at = clock(strip(&self.at));
        at.map_or_else(|| is_wrong("clock", &[]), |at| Ok(Some(at)))
    }
}

/// The job that was asked for, due first after `now`.
pub fn plan(asked: &Asked, now: f64, id: i64, zone: &TimeZone) -> Result<Job, Wrong> {
    let at = asked.clock()?;
    let given = [
        asked.in_minutes.is_some(),
        asked.in_seconds.is_some(),
        at.is_some(),
    ];
    if given.iter().filter(|is_given| **is_given).count() > 1 {
        return is_wrong("one_time", &[]);
    }
    let day = asked.day()?;
    let repeat = asked.repeat;
    if (repeat == Repeat::Every) != (asked.every_minutes != 0) {
        return is_wrong("every", &[]);
    }
    let mut job = Job {
        id,
        action: asked.action,
        text: one_line(&asked.text),
        repeat,
        at: String::new(),
        days: Vec::new(),
        every: asked.every_minutes.into(),
        next: 0.0,
        foreign: false,
        outside: Vec::new(),
    };
    let in_minutes = |minutes: u32| now + MINUTE * f64::from(minutes);
    if let Some(seconds) = asked.in_seconds {
        if repeat != Repeat::None {
            return is_wrong("seconds", &[]);
        }
        job.next = now + f64::from(seconds);
        return Ok(job);
    }
    let found = match (repeat, at) {
        (Repeat::Every, None) => Some(in_minutes(asked.in_minutes.unwrap_or(asked.every_minutes))),
        (Repeat::Every, Some(at)) => next_on(&EVERY_DAY, at, now, zone),
        (Repeat::None, None) => match asked.in_minutes {
            Some(minutes) => Some(in_minutes(minutes)),
            None => return is_wrong("when", &[]),
        },
        (Repeat::None, Some(at)) => once(day, at, now, zone)?,
        (_, None) => return is_wrong("at", &[("repeat", repeat.name())]),
        (_, Some(at)) => {
            job.at = written(at);
            job.days = match repeat {
                Repeat::Weekdays => EVERY_DAY[..5].to_vec(),
                Repeat::Weekends => EVERY_DAY[5..].to_vec(),
                Repeat::Weekly => vec![weekly(day, now, zone)],
                _ => EVERY_DAY.to_vec(),
            };
            next_on(&job.days, at, now, zone)
        }
    };
    job.next = found.map_or_else(|| is_wrong("when", &[]), Ok)?;
    Ok(job)
}

/// The weekday that a weekly job is for: the one named, else today's or tomorrow's.
fn weekly(day: Day, now: f64, zone: &TimeZone) -> u8 {
    if let Day::On(day) = day {
        return day;
    }
    let ahead = u8::from(day == Day::Tomorrow);
    (weekday(local(now, zone).date()) + ahead) % 7
}

/// The next such time on that day, or the soonest.
fn once(day: Day, at: Time, now: f64, zone: &TimeZone) -> Result<Option<f64>, Wrong> {
    let today = local(now, zone).date();
    Ok(match day {
        Day::Any => next_on(&EVERY_DAY, at, now, zone),
        Day::On(day) => next_on(&[day], at, now, zone),
        Day::Tomorrow => after(today, 1)
            .and_then(|date| on(date, at, zone))
            .map(|moment| epoch(&moment)),
        Day::Today => {
            let moment = on(today, at, zone).map(|moment| epoch(&moment));
            if moment.is_some_and(|moment| moment <= now) {
                return is_wrong("passed", &[("at", &written(at))]);
            }
            moment
        }
    })
}
