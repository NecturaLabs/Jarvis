//! How a forecast and a clock time are put into words, for the model and for the owner's ears.

use jiff::{
    ToSpan as _,
    civil::{Date, Time, Weekday},
};

use crate::{
    facts::{FACTS, say},
    text::number,
    weather::{Day, Failed, Forecast},
};

/// What a tool answers: `text` for the model, `spoken` when it can be said as it is, and a note.
#[derive(Debug, Default)]
pub struct Words {
    pub text: String,
    pub spoken: Option<String>,
    pub note: Option<String>,
}

/// "15:42", or "3:42 PM" on a twelve-hour clock.
pub fn spoken_time(at: Time, twelve_hour: bool) -> String {
    if !twelve_hour {
        return format!("{}:{:02}", at.hour(), at.minute());
    }
    let hour = if at.hour() % 12 == 0 {
        12
    } else {
        at.hour() % 12
    };
    let half = if at.hour() < 12 { "AM" } else { "PM" };
    format!("{hour}:{:02} {half}", at.minute())
}

pub fn weekday(day: Date) -> &'static str {
    match day.weekday() {
        Weekday::Monday => "Monday",
        Weekday::Tuesday => "Tuesday",
        Weekday::Wednesday => "Wednesday",
        Weekday::Thursday => "Thursday",
        Weekday::Friday => "Friday",
        Weekday::Saturday => "Saturday",
        Weekday::Sunday => "Sunday",
    }
}

/// "Saturday, 21 November".
pub fn spoken_date(day: Date) -> String {
    const MONTHS: [&str; 12] = [
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ];
    let month = usize::from(day.month().unsigned_abs()) - 1;
    format!("{}, {} {}", weekday(day), day.day(), MONTHS[month])
}

/// "a, b and c".
pub fn spoken_list(parts: &[String], last: &str) -> String {
    match parts {
        [] => String::new(),
        [only] => only.clone(),
        [first @ .., end] => format!("{}{last}{end}", first.join(", ")),
    }
}

/// A place with its country, and the city a region is answered at.
pub fn place_named(place: &str, country: &str, city: &str) -> String {
    if !city.is_empty() {
        format!("{place} ({country}, at {city})")
    } else if country.is_empty() {
        place.to_owned()
    } else {
        format!("{place} ({country})")
    }
}

/// Half goes to the even number, as Python rounds.
#[expect(clippy::cast_possible_truncation, reason = "a temperature or a speed")]
fn round(value: f64) -> i64 {
    value.round_ties_even() as i64
}

/// A chance of rain that is worth saying or was asked for. An unknown one is not a dry day.
fn rain(chance: Option<i64>, details: bool, before: &str) -> String {
    match chance {
        Some(chance) if details || chance >= FACTS.forecast.worth_rain => {
            format!("{before}{chance} percent chance of rain")
        }
        _ => String::new(),
    }
}

/// Whether a condition reads as a state ("partly cloudy") and not as what falls ("light rain").
fn is_state(condition: &str) -> bool {
    FACTS.forecast.states.iter().any(|state| state == condition)
}

fn will_be(condition: &str) -> String {
    let verb = if is_state(condition) { "be" } else { "bring" };
    format!("{verb} {condition}")
}

/// A forecast with what it is about and how it is said.
pub struct Report<'a> {
    pub forecast: &'a Forecast,
    pub place: &'a str,
    pub temperature_unit: &'a str,
    pub wind_unit: &'a str,
    /// Whether the wind and every chance of rain were asked for.
    pub details: bool,
}

impl Report<'_> {
    fn unit(&self) -> &str {
        let units = &FACTS.forecast.units;
        units
            .get(self.temperature_unit)
            .map_or("degrees", String::as_str)
    }

    fn day(&self, day: &Day, label: &str) -> String {
        format!(
            "{label}: {}, {} to {} {}{}",
            day.condition,
            round(day.low),
            round(day.high),
            self.unit(),
            rain(day.rain, self.details, ", "),
        )
    }

    /// The weather now, today, tomorrow or for the week.
    pub fn weather(&self, when: &str) -> Result<Words, Failed> {
        let (at, label) = match when {
            "now" => return Ok(self.now()),
            "today" => (0, "Today"),
            "tomorrow" => (1, "Tomorrow"),
            _ => return self.week(),
        };
        let Some(day) = self.forecast.days.get(at) else {
            return Err(say("weather", "no_when", &[("when", when)]));
        };
        Ok(Words {
            text: format!("Weather in {}. {}.", self.place, self.day(day, label)),
            spoken: Some(format!(
                "{label} will {}, with temperatures from {} to {} degrees{}.",
                will_be(day.condition),
                round(day.low),
                round(day.high),
                rain(day.rain, self.details, " and a "),
            )),
            note: None,
        })
    }

    fn now(&self) -> Words {
        let (now, unit) = (&self.forecast.now, self.unit());
        let differs = (now.feels_like - now.temperature).abs() >= FACTS.forecast.worth_saying;
        let mut parts = vec![
            format!("{} {unit}", round(now.temperature)),
            now.condition.to_owned(),
        ];
        if differs {
            parts.push(format!("feels like {} {unit}", round(now.feels_like)));
        }
        if let Some(wind) = FACTS.forecast.winds.get(self.wind_unit)
            && (self.details || now.wind >= wind.strong)
        {
            parts.push(format!("wind {} {}", round(now.wind), wind.words));
        }
        if self.details && now.rain != 0.0 {
            parts.push(format!("{} millimetres of precipitation", number(now.rain)));
        }
        // "and" also joins a condition that has a "with" of its own.
        let joined = if is_state(now.condition) || now.condition.contains(" with ") {
            " and "
        } else {
            ", with "
        };
        let feels = if differs {
            format!(", feeling like {}", round(now.feels_like))
        } else {
            String::new()
        };
        Words {
            text: format!("Weather in {} now: {}.", self.place, parts.join(", ")),
            spoken: Some(format!(
                "It's {} degrees{joined}{}{feels}.",
                round(now.temperature),
                now.condition
            )),
            note: None,
        }
    }

    fn week(&self) -> Result<Words, String> {
        let days = &self.forecast.days;
        if days.is_empty() {
            return Err(say("weather", "no_when", &[("when", "the week")]));
        }
        let wet = |day: &&Day| {
            day.rain
                .is_some_and(|rain| rain >= FACTS.forecast.worth_rain)
        };
        let wet: Vec<String> = days
            .iter()
            .filter(wet)
            .map(|day| weekday(day.date).to_owned())
            .collect();
        let summary = if !wet.is_empty() {
            format!(", rain likely on {}", spoken_list(&wet, " and "))
        } else if days.iter().all(|day| day.rain.is_some()) {
            ", little rain expected".to_owned()
        } else {
            String::new() // a day without a chance: nothing says it stays dry
        };
        let low = days.iter().map(|day| day.low).fold(f64::INFINITY, f64::min);
        let high = days
            .iter()
            .map(|day| day.high)
            .fold(f64::NEG_INFINITY, f64::max);
        let lines: Vec<String> = days
            .iter()
            .map(|day| self.day(day, weekday(day.date)))
            .collect();
        Ok(Words {
            text: format!(
                "Week in {}: {} to {} {}{summary}. {}.",
                self.place,
                round(low),
                round(high),
                self.unit(),
                lines.join("; "),
            ),
            ..Words::default()
        })
    }

    /// The weather at an hour of today or tomorrow. "Now" means the next such hour at the place.
    pub fn hour(&self, when: &str, hour: i8, twelve_hour: bool) -> Result<Words, Failed> {
        let here = &self.forecast.local_now;
        let today = match (here.get(..10), self.forecast.days.first()) {
            (Some(today), _) => {
                crate::weather::date(today).ok_or_else(|| say("weather", "bad_day", &[]))?
            }
            (None, Some(day)) => day.date,
            (None, None) => return Err(say("weather", "no_day", &[])),
        };
        let passed = here
            .get(11..13)
            .and_then(|now| now.parse::<i8>().ok())
            .is_some_and(|now| now > hour);
        let tomorrow = when == "tomorrow" || (when == "now" && passed);
        let day = if tomorrow {
            today.saturating_add(1.day())
        } else {
            today
        };
        let wanted = format!("{day}T{hour:02}:00");
        let Some(found) = self.forecast.hours.iter().find(|hour| hour.time == wanted) else {
            let day = if tomorrow { "tomorrow" } else { "today" };
            let fill = [("hour", &hour.to_string()[..]), ("day", day)];
            return Err(say("weather", "no_hour", &fill));
        };
        let label = if tomorrow { "Tomorrow" } else { "Today" };
        let clock = Time::new(hour, 0, 0, 0).unwrap_or_default();
        let degrees = round(found.temperature);
        Ok(Words {
            text: format!(
                "Weather in {}. {label} at {hour:02}:00: {}, {degrees} {}{}.",
                self.place,
                found.condition,
                self.unit(),
                rain(found.rain, self.details, ", "),
            ),
            spoken: Some(format!(
                "{label} at {} will {}, at {degrees} degrees{}.",
                spoken_time(clock, twelve_hour),
                will_be(found.condition),
                rain(found.rain, self.details, ", with a "),
            )),
            note: None,
        })
    }
}
