//! When a job is due, as it is said.

use jarvis_tools_web::forecast::{spoken_time, weekday};
use jiff::{ZonedDateTime, civil::Date, tz::TimeZone};

use crate::{
    facts::{FACTS, when},
    job::{Job, Repeat, whole},
    times::local,
};

const HOUR: i64 = 60;

/// The moment from which the times are said, and how.
pub struct Now<'a> {
    pub epoch: f64,
    pub zone: &'a TimeZone,
    pub twelve_hour: bool,
}

impl Now<'_> {
    /// When a job is due: "today at 7:30 AM", "every day at 7:30 AM". One whose time passed while nothing
    /// was there to take it is overdue.
    pub fn due(&self, job: &Job) -> String {
        let moment = local(job.next, self.zone);
        let clock = self.clock(&moment);
        match job.repeat {
            Repeat::None => {}
            Repeat::Every => return self.every(job, &moment, &clock),
            repeat => {
                let day = job
                    .days
                    .first()
                    .and_then(|&day| FACTS.days.get(usize::from(day)));
                let day = day.map_or_else(String::new, |day| capital(day));
                return when(repeat.name(), &[("clock", &clock), ("weekday", &day)]);
            }
        }
        if job.next < self.epoch {
            return self.overdue(&moment, &clock);
        }
        let seconds = whole(job.next - self.epoch);
        if (1..FACTS.limits.seconds_under).contains(&seconds) {
            let name = if seconds == 1 { "second" } else { "seconds" };
            return when(name, &[("count", &seconds.to_string())]);
        }
        self.day_of(&moment, &clock)
    }

    /// The time of day.
    fn clock(&self, moment: &ZonedDateTime) -> String {
        spoken_time(moment.time(), self.twelve_hour)
    }

    /// How many days after today.
    fn days_to(&self, date: Date) -> i32 {
        let today = local(self.epoch, self.zone).date();
        today.until(date).map_or(0, |days| days.get_days())
    }

    /// The day and time of a moment: "tomorrow at 9:00 AM".
    pub fn on_day(&self, moment: f64) -> String {
        let moment = local(moment, self.zone);
        self.day_of(&moment, &self.clock(&moment))
    }

    fn day_of(&self, moment: &ZonedDateTime, clock: &str) -> String {
        const WEEK: i32 = 7;
        match self.days_to(moment.date()) {
            0 => when("today", &[("clock", clock)]),
            1 => when("tomorrow", &[("clock", clock)]),
            days if days < WEEK => dated("weekday", moment, clock),
            _ => dated("date", moment, clock),
        }
    }

    fn overdue(&self, moment: &ZonedDateTime, clock: &str) -> String {
        let since = match self.days_to(moment.date()) {
            0 => clock.to_owned(),
            -1 => when("yesterday", &[("clock", clock)]),
            _ => dated("past", moment, clock),
        };
        when("overdue", &[("since", &since)])
    }

    fn every(&self, job: &Job, moment: &ZonedDateTime, clock: &str) -> String {
        let next = if job.next < self.epoch {
            self.overdue(moment, clock)
        } else if self.days_to(moment.date()) == 0 {
            when("next_at", &[("clock", clock)])
        } else {
            when("next", &[("when", &self.day_of(moment, clock))])
        };
        let (name, count) = match job.every {
            HOUR => ("every_hour", 1),
            minutes if minutes >= HOUR && minutes % HOUR == 0 => ("every_hours", minutes / HOUR),
            minutes => ("every_minutes", minutes),
        };
        when(name, &[("count", &count.to_string()), ("next", &next)])
    }
}

fn dated(name: &str, moment: &ZonedDateTime, clock: &str) -> String {
    let (day, month) = (moment.day().to_string(), moment.strftime("%B").to_string());
    let with = [
        ("weekday", weekday(moment.date())),
        ("day", &day),
        ("month", &month),
        ("clock", clock),
    ];
    when(name, &with)
}

fn capital(day: &str) -> String {
    let (first, rest) = day.split_at(1);
    first.to_ascii_uppercase() + rest
}
