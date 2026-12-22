//! Places and forecasts from Open-Meteo. Only numbers, codes and checked names are taken from its
//! answers, so nothing it says is outside text.

use http::StatusCode;
use jiff::civil::Date;
use serde_json::Value;

use crate::{
    client::{Client, Manner},
    facts::{FACTS, say},
    places::{bare, offset},
    service::{self, Problem},
    text::{self, is_space},
};

/// Why there is no forecast, in words for the model.
pub type Failed = String;

fn failed(name: &str) -> Failed {
    say("weather", name, &[])
}

#[derive(Clone, Debug)]
pub struct Place {
    pub latitude: f64,
    pub longitude: f64,
    pub zone: String,
    /// The ISO code, or "".
    pub country: String,
    /// The city a region is answered at, or "".
    pub city: String,
}

pub struct Now {
    pub temperature: f64,
    pub feels_like: f64,
    pub condition: &'static str,
    pub wind: f64,
    pub rain: f64,
}

pub struct Day {
    pub date: Date,
    pub condition: &'static str,
    pub high: f64,
    pub low: f64,
    /// In percent, or `None` when the service gave none.
    pub rain: Option<i64>,
}

pub struct Hour {
    /// "2026-11-21T15:00", on the place's own clock.
    pub time: String,
    pub condition: &'static str,
    pub temperature: f64,
    pub rain: Option<i64>,
}

pub struct Forecast {
    pub now: Now,
    pub days: Vec<Day>,
    pub hours: Vec<Hour>,
    /// The place's own clock, or "" when the service gave none.
    pub local_now: String,
}

async fn ask(client: &Client, address: &str, query: &[(&str, String)]) -> Result<Value, Failed> {
    let limit = FACTS.limits.answer_bytes;
    let said = service::ask(client, address, query, Manner::public(), limit)
        .await
        .map_err(|problem| match problem {
            Problem::Down => failed("down"),
            Problem::TooLarge => failed("large"),
        })?;
    if said.status != StatusCode::OK {
        return Err(failed("error"));
    }
    service::json(&said.body).ok_or_else(|| failed("unreadable"))
}

fn number(value: Option<&Value>) -> Result<f64, Failed> {
    value
        .and_then(Value::as_f64)
        .ok_or_else(|| failed("number"))
}

#[expect(clippy::cast_possible_truncation, reason = "a percentage or a code")]
fn whole(value: f64) -> i64 {
    value as i64
}

fn chance(value: Option<&Value>) -> Result<Option<i64>, Failed> {
    match value {
        None | Some(Value::Null) => Ok(None),
        value => number(value).map(|chance| Some(whole(chance))),
    }
}

fn condition(code: Option<&Value>) -> Result<&'static str, Failed> {
    let code = whole(number(code)?).to_string();
    let known = FACTS.forecast.conditions.get(&code);
    Ok(known.map_or("unsettled", String::as_str))
}

fn checked_zone(name: &str) -> Result<String, Failed> {
    offset(name, jiff::Timestamp::now()).ok_or_else(|| failed("zone"))?;
    Ok(name.to_owned())
}

/// "Springfield (Illinois)" or "Springfield, Illinois, USA": the name, and what picks among places
/// called so.
fn qualified(name: &str) -> (&str, Vec<String>) {
    let mut parts = name.trim_matches(is_space).split([',', '(', ')']);
    let said = parts.next().unwrap_or_default().trim_matches(is_space);
    let qualifiers: Vec<String> = parts.map(bare).filter(|part| !part.is_empty()).collect();
    if said.is_empty() || qualifiers.is_empty() {
        (name, Vec::new())
    } else {
        (said, qualifiers)
    }
}

/// The best-known place called `name`, or the one its state or country picks.
pub async fn find(client: &Client, name: &str) -> Result<Option<Place>, Failed> {
    let (said, qualifiers) = qualified(name);
    let count = if qualifiers.is_empty() {
        1
    } else {
        FACTS.limits.place_choices
    };
    let query = [
        ("name", said.to_owned()),
        ("count", count.to_string()),
        ("language", "en".into()),
        ("format", "json".into()),
    ];
    let answer = ask(client, &FACTS.services.geocode, &query).await?;
    let found = answer["results"].as_array().map_or(&[][..], Vec::as_slice);
    let word = |place: &Value, key| service::words(place.get(key));
    let matched = |place: &Value| {
        let known = ["country", "country_code", "admin1"].map(|key| bare(&word(place, key)));
        qualifiers
            .iter()
            .filter(|part| known.contains(part))
            .count()
    };
    let mut best: Option<&Value> = None;
    for place in found.iter().filter(|place| place.is_object()) {
        if best.is_none_or(|best| matched(place) > matched(best)) {
            best = Some(place);
        }
    }
    let Some(place) = best else {
        return Ok(None);
    };
    let country = word(place, "country_code");
    let is_code = country.len() == 2 && country.bytes().all(|byte| byte.is_ascii_uppercase());
    Ok(Some(Place {
        latitude: number(place.get("latitude"))?,
        longitude: number(place.get("longitude"))?,
        zone: checked_zone(&word(place, "timezone"))?,
        country: if is_code { country } else { String::new() },
        city: String::new(),
    }))
}

/// The weather at a point now and for the next days, by the hour with `hours`.
pub async fn forecast(
    client: &Client,
    (latitude, longitude): (f64, f64),
    (temperature_unit, wind_unit): (&str, &str),
    hours: bool,
) -> Result<Forecast, Failed> {
    let asked = &FACTS.forecast;
    let mut query = vec![
        ("latitude", text::number(latitude)),
        ("longitude", text::number(longitude)),
        ("current", asked.current.clone()),
        ("daily", asked.daily.clone()),
        ("timezone", "auto".into()),
        ("forecast_days", FACTS.limits.forecast_days.to_string()),
        ("temperature_unit", temperature_unit.to_owned()),
        ("wind_speed_unit", wind_unit.to_owned()),
    ];
    if hours {
        query.push(("hourly", asked.hourly.clone()));
    }
    let answer = ask(client, &FACTS.services.forecast, &query).await?;
    let current = &answer["current"];
    let now = Now {
        temperature: number(current.get("temperature_2m"))?,
        feels_like: number(current.get("apparent_temperature"))?,
        condition: condition(current.get("weather_code"))?,
        wind: number(current.get("wind_speed_10m"))?,
        rain: number(current.get("precipitation"))?,
    };
    let local_now = current["time"].as_str().filter(|time| shaped(time, false));
    Ok(Forecast {
        now,
        days: days(&answer["daily"])?,
        hours: if hours {
            by_the_hour(&answer["hourly"])?
        } else {
            Vec::new()
        },
        local_now: local_now.unwrap_or_default().to_owned(),
    })
}

/// Whether a text looks like "2026-11-21T15:07", with `on_the_hour` only like "2026-11-21T15:00".
fn shaped(time: &str, on_the_hour: bool) -> bool {
    let digits = |c: &(usize, u8)| c.1.is_ascii_digit();
    time.len() == 16
        && time.bytes().enumerate().all(|at| match at.0 {
            4 | 7 => at.1 == b'-',
            10 => at.1 == b'T',
            13 => at.1 == b':',
            _ => digits(&at),
        })
        && (!on_the_hour || time.ends_with(":00"))
}

fn columns<'a, const N: usize>(
    table: &'a Value,
    names: [&str; N],
    missing: &str,
) -> Result<[&'a [Value]; N], Failed> {
    let mut columns = [&[][..]; N];
    for (column, name) in columns.iter_mut().zip(names) {
        *column = table[name].as_array().ok_or_else(|| failed(missing))?;
    }
    Ok(columns)
}

fn days(daily: &Value) -> Result<Vec<Day>, Failed> {
    let names = [
        "time",
        "weather_code",
        "temperature_2m_max",
        "temperature_2m_min",
        "precipitation_probability_max",
    ];
    let table = columns(daily, names, "days")?;
    let rows = table.iter().map(|column| column.len()).min().unwrap_or(0);
    let mut days = Vec::new();
    for row in 0..rows {
        let [time, code, high, low, rain] = table.map(|column| column.get(row));
        let Some(date) = time.and_then(Value::as_str).and_then(date) else {
            continue;
        };
        days.push(Day {
            date,
            condition: condition(code)?,
            high: number(high)?,
            low: number(low)?,
            rain: chance(rain)?,
        });
    }
    Ok(days)
}

/// A date written as "2026-11-21".
pub fn date(text: &str) -> Option<Date> {
    let shape = |(at, byte): (usize, u8)| {
        if matches!(at, 4 | 7) {
            byte == b'-'
        } else {
            byte.is_ascii_digit()
        }
    };
    if text.len() != 10 || !text.bytes().enumerate().all(shape) || text.starts_with("0000") {
        return None;
    }
    text.parse().ok()
}

fn by_the_hour(hourly: &Value) -> Result<Vec<Hour>, Failed> {
    let names = [
        "time",
        "weather_code",
        "temperature_2m",
        "precipitation_probability",
    ];
    let table = columns(hourly, names, "hours")?;
    let rows = table.iter().map(|column| column.len()).min().unwrap_or(0);
    let hour = |row: usize| {
        let [time, code, temperature, rain] = table.map(|column| column.get(row));
        let time = time?.as_str().filter(|time| shaped(time, true))?;
        Some(Hour {
            time: time.to_owned(),
            condition: condition(code).ok()?,
            temperature: number(temperature).ok()?,
            rain: chance(rain).ok()?,
        })
    };
    // An hour with a time that is not one, or without a number, is left out.
    Ok((0..rows).filter_map(hour).collect())
}
