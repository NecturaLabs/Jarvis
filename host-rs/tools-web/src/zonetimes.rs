//! Times that a page or a search result gives in a named zone, turned into the user's own clock.
//!
//! The model is asked whether "11:00 AM PST" is over, and worked that out wrong. Only a time with its
//! zone beside it counts. A name that stands for several zones is left out, or read as the one that
//! North American pages mean.

use jiff::{
    Timestamp,
    civil::{DateTime, Time},
    tz::{AmbiguousOffset, Offset, TimeZone},
};

use crate::{
    facts::{FACTS, say},
    forecast::{spoken_time, weekday},
    tools::utc_offset,
};

/// Each zone's hours ahead of UTC.
const HOURS: [(&str, i8); 18] = [
    ("UTC", 0),
    ("GMT", 0),
    ("PST", -8),
    ("PDT", -7),
    ("MST", -7),
    ("MDT", -6),
    ("CST", -6),
    ("CDT", -5),
    ("EST", -5),
    ("EDT", -4),
    ("CET", 1),
    ("CEST", 2),
    ("EET", 2),
    ("EEST", 3),
    ("JST", 9),
    ("KST", 9),
    ("AEST", 10),
    ("AEDT", 11),
];
/// Said without summer or winter: the one in force on the day.
const PLACES: [(&str, &str); 4] = [
    ("PT", "America/Los_Angeles"),
    ("MT", "America/Denver"),
    ("CT", "America/Chicago"),
    ("ET", "America/New_York"),
];

/// A time as a text has it, with the letters of its zone as they stand there.
struct Written<'a> {
    hour: i8,
    minute: Option<i8>,
    /// `a` or `p`, whichever case it had.
    half: Option<u8>,
    zone: &'a str,
}

impl Written<'_> {
    /// The hour and minute, unless it is no time ("16 GMT").
    fn time(&self) -> Option<Time> {
        let hour = match self.half {
            Some(half) if (1..=12).contains(&self.hour) => {
                self.hour % 12 + if half == b'p' { 12 } else { 0 }
            }
            Some(_) => return None,
            None if self.minute.is_none() || self.hour > 23 => return None,
            None => self.hour,
        };
        Time::new(hour, self.minute.unwrap_or(0), 0, 0).ok()
    }
}

fn number(digits: &[u8]) -> i8 {
    digits
        .iter()
        .fold(0, |all, digit| all * 10 + (digit - b'0') as i8)
}

/// Up to three blanks.
fn blanks(text: &[u8]) -> usize {
    let blank = |byte: &&u8| matches!(byte, b' ' | b'\t'..=b'\r');
    text.iter().take(3).take_while(blank).count()
}

/// The time written at the start of `text`, and its length: digits, perhaps minutes, perhaps a half of
/// the day, and a zone that ends there.
fn written(text: &str) -> Option<(Written<'_>, usize)> {
    let bytes = text.as_bytes();
    let rest = |at: usize| bytes.get(at..).unwrap_or_default();
    let digits = bytes.iter().take(2).take_while(|it| it.is_ascii_digit());
    let digits = digits.count();
    if digits == 0 {
        return None;
    }
    let mut at = digits;
    let mut minute = None;
    if let [b':', tens @ b'0'..=b'5', ones @ b'0'..=b'9', ..] = rest(at) {
        minute = Some(number(&[*tens, *ones]));
        at += 3;
    }
    at += blanks(rest(at));
    let mut half = None;
    if let Some(half_at @ (b'a' | b'p')) = rest(at).first().map(u8::to_ascii_lowercase) {
        let dot = usize::from(rest(at + 1).first() == Some(&b'.'));
        if let Some(b'm' | b'M') = rest(at + 1 + dot).first() {
            half = Some(half_at);
            at += 2 + dot;
            at += usize::from(rest(at).first() == Some(&b'.'));
            at += blanks(rest(at));
        }
    }
    at += usize::from(rest(at).first() == Some(&b'('));
    let letters = rest(at).iter().take_while(|it| it.is_ascii_alphabetic());
    let end = at + letters.count();
    let zone = &text[at..end];
    let ends = match rest(end) {
        [b'0'..=b'9' | b'_', ..] | [b'+' | b'-', b'0'..=b'9', ..] => false,
        _ => true,
    };
    let is_zone = |name: &str| name.eq_ignore_ascii_case(zone);
    let is_known =
        HOURS.iter().any(|(name, _)| is_zone(name)) || PLACES.iter().any(|(name, _)| is_zone(name));
    let hour = number(&bytes[..digits]);
    (ends && is_known).then_some((
        Written {
            hour,
            minute,
            half,
            zone,
        },
        end,
    ))
}

/// Every time in `text`, one after the other.
fn found(text: &str) -> impl Iterator<Item = Written<'_>> {
    let mut at = 0;
    std::iter::from_fn(move || {
        while let Some(next) = text[at..].bytes().position(|it| it.is_ascii_digit()) {
            let start = at + next;
            let before = text[..start].bytes().next_back();
            let is_free = !before.is_some_and(|it| matches!(it, b'0'..=b'9' | b':' | b'.'));
            if is_free && let Some((time, length)) = written(&text[start..]) {
                at = start + length;
                return Some(time);
            }
            at = start + 1;
        }
        None
    })
}

/// The moment a zone's clock shows `time` on the day it has at `now`.
fn moment(zone: &str, time: Time, now: Timestamp) -> Option<(DateTime, Timestamp)> {
    let zone = match PLACES.iter().find(|(name, _)| *name == zone) {
        Some((_, place)) => TimeZone::get(place).ok()?,
        None => {
            let (_, hours) = HOURS.iter().find(|(name, _)| *name == zone)?;
            TimeZone::fixed(Offset::constant(*hours))
        }
    };
    let here = zone.to_datetime(now);
    // An hour that comes twice is the one of the two that `now` is in.
    let is_second = matches!(
        zone.to_ambiguous_timestamp(here).offset(),
        AmbiguousOffset::Fold { after, .. } if after == zone.to_offset(now)
    );
    let there = here.date().to_datetime(time);
    let offset = match zone.to_ambiguous_timestamp(there).offset() {
        AmbiguousOffset::Unambiguous { offset } => offset,
        AmbiguousOffset::Gap { before, after } | AmbiguousOffset::Fold { before, after } => {
            if is_second {
                after
            } else {
                before
            }
        }
    };
    Some((there, offset.to_timestamp(there).ok()?))
}

/// Whether `at` was reached at `now`, and how far off it is.
fn away(at: Timestamp, now: Timestamp) -> String {
    #[expect(clippy::cast_precision_loss, reason = "a day or two of microseconds")]
    let minutes = (at.as_microsecond() - now.as_microsecond()) as f64 / 1e6 / 60.0;
    let minutes = minutes.round_ties_even();
    let (hours, rest) = ((minutes.abs() / 60.0).floor(), minutes.abs() % 60.0);
    let mut span = Vec::new();
    if hours > 0.0 {
        span.push(format!("{hours} h"));
    }
    if rest > 0.0 {
        span.push(format!("{rest} min"));
    }
    let span = span.join(" ");
    if span.is_empty() {
        "right now".into()
    } else if minutes > 0.0 {
        format!("NOT reached yet, {span} to go")
    } else {
        format!("passed {span} ago")
    }
}

/// The user's clock.
#[derive(Clone, Copy, Debug)]
pub struct Here {
    pub now: Timestamp,
    /// The seconds it is ahead of UTC.
    pub ahead: i32,
    pub twelve_hour: bool,
}

/// The zone times in `text` on the user's clock, and the time now; "" for none.
///
/// Each is read as today's in its own zone, and said as ahead or past: given the two clock times alone,
/// the model still called a thing over that had an hour to go. A day the page names is not read, so the
/// note says it holds for today only.
pub fn note(text: &str, clock: Here) -> String {
    let offset = Offset::from_seconds(clock.ahead).unwrap_or(Offset::UTC);
    let mut told: Vec<(String, String)> = Vec::new();
    for written in found(text) {
        if written.zone.bytes().any(|it| it.is_ascii_lowercase()) {
            continue;
        }
        let Some(time) = written.time() else {
            continue;
        };
        let Some((there, at)) = moment(written.zone, time, clock.now) else {
            continue;
        };
        let here = offset.to_datetime(at);
        let day = match here.date().cmp(&there.date()) {
            std::cmp::Ordering::Greater => " the next day",
            std::cmp::Ordering::Less => " the day before",
            std::cmp::Ordering::Equal => "",
        };
        let said = format!(
            "{} {}",
            spoken_time(there.time(), clock.twelve_hour),
            written.zone
        );
        if !told.iter().any(|(known, _)| *known == said) {
            let shown = spoken_time(here.time(), clock.twelve_hour);
            let line = format!("- {said} is {shown}{day}: {}", away(at, clock.now));
            told.push((said, line));
        }
        if told.len() >= FACTS.answers.zone_times {
            break;
        }
    }
    if told.is_empty() {
        return String::new();
    }
    let lines: Vec<_> = told.into_iter().map(|(_, line)| line).collect();
    let (here, utc) = (
        offset.to_datetime(clock.now),
        Offset::UTC.to_datetime(clock.now),
    );
    let day = format!(
        "{}, {} {}",
        weekday(here.date()),
        here.day(),
        here.strftime("%B")
    );
    let utc = format!("{:02}:{:02}", utc.hour(), utc.minute());
    say(
        "answers",
        "times",
        &[
            ("offset", &utc_offset(clock.ahead)),
            ("clock", &spoken_time(here.time(), clock.twelve_hour)),
            ("day", &day),
            ("utc", &utc),
            ("lines", &lines.join("\n")),
        ],
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn said(text: &str) -> String {
        let now: Timestamp = "2026-12-05T21:30:00Z".parse().unwrap();
        note(
            text,
            Here {
                now,
                ahead: 7200,
                twelve_hour: false,
            },
        )
    }

    #[test]
    fn a_time_with_its_zone_is_said_on_the_users_clock() {
        let note = said("It ends at 11:00 AM PST, and 7 p.m. (UTC) for others; 5:15 PM ET too.");
        for line in [
            "(UTC+2), if they mean today. It is now 23:30 on Saturday, 5 December (21:30 UTC).",
            "- 11:00 PST is 21:00: passed 2 h 30 min ago",
            "- 19:00 UTC is 21:00: passed 2 h 30 min ago",
            "- 17:15 ET is 0:15 the next day: NOT reached yet, 45 min to go",
        ] {
            assert!(note.contains(line), "{note}");
        }
    }

    #[test]
    fn what_only_looks_like_one_is_none() {
        for text in [
            "16 GMT",
            "25:00 UTC",
            "13 PM UTC",
            "11:00 am pst",
            "2024.11:00 UTC",
            "UTC+2",
            "11:00 UTC+2",
            "11:00 UTCX",
            "11:00    UTC",
            "11:00 IST",
            "11:00 \u{212a}ST",
        ] {
            assert_eq!(said(text), "", "{text}");
        }
    }
}
