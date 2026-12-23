//! The two tools that are answered whole here: `time_now` and `weather`.

use jiff::{
    Timestamp,
    civil::{Date, DateTime},
    tz::Offset,
};
use serde::Deserialize;

use crate::{
    client::Client,
    facts::{FACTS, say},
    forecast::{Report, Words, place_named, spoken_date, spoken_list, spoken_time, weekday},
    places::{self, Country},
    text::is_space,
    weather::{self, Failed, Place},
};

/// What the owner set and what time it is, sent along with every call.
#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default)]
pub struct Setting {
    /// Microseconds since 1970.
    pub now: i64,
    /// The seconds this PC's clock is ahead of UTC.
    pub ahead: i32,
    pub twelve_hour: bool,
    pub home: Home,
    pub temperature_unit: String,
    pub wind_unit: String,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct Home {
    pub place: String,
    pub point: Option<(f64, f64)>,
}

/// The home's point as the geocoder gave it, for the name it was asked for.
pub type FoundHome = tokio::sync::Mutex<Option<(String, (f64, f64))>>;

#[derive(Deserialize)]
pub struct TimeAsked {
    #[serde(default)]
    what: Option<String>,
    #[serde(default)]
    place: String,
}

#[derive(Deserialize)]
pub struct WeatherAsked {
    #[serde(default)]
    when: Option<String>,
    #[serde(default)]
    hour: Option<i8>,
    #[serde(default)]
    place: String,
    #[serde(default)]
    details: bool,
}

struct Clock<'a> {
    now: Timestamp,
    here: i32,
    setting: &'a Setting,
}

impl Clock<'_> {
    fn at(&self, ahead: i32) -> DateTime {
        let offset = Offset::from_seconds(ahead).unwrap_or(Offset::UTC);
        offset.to_datetime(self.now)
    }

    fn time(&self, ahead: i32) -> String {
        spoken_time(self.at(ahead).time(), self.setting.twelve_hour)
    }

    fn day(&self, ahead: i32) -> Date {
        self.at(ahead).date()
    }
}

fn no_retry(failed: &str) -> Failed {
    format!("{failed}. {}", say("step", "no_retry", &[]))
}

/// A state or province at its main city, else the geocoder's place.
async fn find(client: &Client, place: &str) -> Result<Place, Failed> {
    if let Some(region) = places::region(place) {
        return Ok(Place {
            latitude: region.latitude,
            longitude: region.longitude,
            zone: region.zone.clone(),
            country: region.country.clone(),
            city: region.city.clone(),
        });
    }
    geocoded(client, place).await
}

async fn geocoded(client: &Client, place: &str) -> Result<Place, Failed> {
    weather::find(client, place)
        .await
        .map_err(|failed| no_retry(&failed))?
        .ok_or_else(|| say("weather", "no_place", &[("place", place)]))
}

fn no_zone() -> Failed {
    no_retry(&say("weather", "zone", &[]))
}

/// The time or the date, here or at a place. A country with several clocks gets each of them.
pub async fn time_now(
    client: &Client,
    asked: TimeAsked,
    setting: &Setting,
) -> Result<Words, Failed> {
    let clock = Clock {
        now: Timestamp::from_microsecond(setting.now).unwrap_or_default(),
        here: setting.ahead,
        setting,
    };
    let date_asked = asked.what.as_deref() == Some("date");
    let place = asked.place.trim_matches(is_space);
    let (ahead, whole, said) = if place.is_empty() {
        (clock.here, String::new(), String::new())
    } else if let Some(country) = places::country(place) {
        let zones = places::clocks(country, clock.now).ok_or_else(no_zone)?;
        if zones.len() > 1 {
            return of_country(&clock, country, place, date_asked).ok_or_else(no_zone);
        }
        let first = country.zones.first().ok_or_else(no_zone)?;
        let ahead = places::offset(&first.name, clock.now).ok_or_else(no_zone)?;
        let named = place_named(place, &country.code, "");
        (ahead, format!(" in {named}"), format!(" in {place}"))
    } else {
        let found = find(client, place).await?;
        let ahead = places::offset(&found.zone, clock.now).ok_or_else(no_zone)?;
        let named = place_named(place, &found.country, &found.city);
        (ahead, format!(" in {named}"), format!(" in {place}"))
    };
    let day = clock.day(ahead);
    let answer = if date_asked {
        spoken_date(day)
    } else {
        clock.time(ahead)
    };
    let other = other_reading(&clock, place, date_asked, &answer)?;
    let spoken = Some(format!("It's {answer}{said}."));
    // Only what was asked: the model reads every word it is given aloud.
    Ok(if date_asked {
        Words {
            text: format!("Date{whole}: {answer} {}.{other}", day.year()),
            spoken,
            note: None,
        }
    } else {
        Words {
            text: format!("Time{whole}: {answer}.{other}"),
            spoken,
            note: Some(zone_note(&clock, ahead)),
        }
    })
}

/// The zone a time is in, for the model to set a time given in another zone against.
fn zone_note(clock: &Clock<'_>, ahead: i32) -> String {
    let utc = clock.at(0).time();
    let utc = format!("{:02}:{:02}", utc.hour(), utc.minute());
    say(
        "time",
        "note",
        &[("offset", &utc_offset(ahead)), ("utc", &utc)],
    )
}

/// How far a clock is ahead of UTC, in words: "UTC+2", "UTC-3:30", "UTC+0".
pub fn utc_offset(ahead: i32) -> String {
    let minutes = (f64::from(ahead) / 60.0).round_ties_even();
    let sign = if minutes < 0.0 { '-' } else { '+' };
    let (hours, rest) = ((minutes.abs() / 60.0).floor(), minutes.abs() % 60.0);
    let mut offset = format!("UTC{sign}{hours}");
    if rest != 0.0 {
        offset.push_str(&format!(":{rest:02}"));
    }
    offset
}

/// The time or date in the region a plain name may also mean, when it is another one.
fn other_reading(
    clock: &Clock<'_>,
    place: &str,
    date_asked: bool,
    said: &str,
) -> Result<String, Failed> {
    let Some(region) = places::also_meant(place) else {
        return Ok(String::new());
    };
    let ahead = places::offset(&region.zone, clock.now).ok_or_else(no_zone)?;
    let other = if date_asked {
        spoken_date(clock.day(ahead))
    } else {
        clock.time(ahead)
    };
    if other == said {
        return Ok(String::new());
    }
    let kind = &FACTS.regions.kinds[&region.country];
    Ok(format!(
        " If the {kind} was meant: {other} (at {}).",
        region.city
    ))
}

/// The time on each of a country's clocks, east to west, or the dates they show.
fn of_country(
    clock: &Clock<'_>,
    country: &Country,
    place: &str,
    date_asked: bool,
) -> Option<Words> {
    let zones = places::clocks(country, clock.now)?;
    let mut ahead = Vec::new();
    for zone in &zones {
        ahead.push((places::offset(&zone.name, clock.now)?, zone.city()));
    }
    if date_asked {
        return Some(dates_of_country(clock, place, &ahead));
    }
    let here = clock.day(clock.here);
    let parts: Vec<String> = ahead
        .iter()
        .map(|(ahead, city)| {
            let day = clock.day(*ahead);
            let day = if day == here {
                String::new()
            } else {
                format!(" {}", weekday(day))
            };
            format!("{}{day} in {city}", clock.time(*ahead))
        })
        .collect();
    let listed = spoken_list(&parts, " and ");
    let count = zones.len();
    Some(Words {
        text: format!("Time in {place}, on its {count} clocks now: {listed}."),
        spoken: Some(format!("In {place}, it's {listed}.")),
        note: None,
    })
}

fn dates_of_country(clock: &Clock<'_>, place: &str, zones: &[(i32, String)]) -> Words {
    let mut days: Vec<(Date, Vec<String>)> = Vec::new();
    for (ahead, city) in zones {
        let day = clock.day(*ahead);
        match days.iter_mut().find(|(known, _)| *known == day) {
            Some((_, cities)) => cities.push(city.clone()),
            None => days.push((day, vec![city.clone()])),
        }
    }
    if let [(day, _)] = days[..] {
        let said = spoken_date(day);
        return Words {
            text: format!("Date in {place}: {said} {}.", day.year()),
            spoken: Some(format!("It's {said} in {place}.")),
            note: None,
        };
    }
    let listed = |year: bool| -> Vec<String> {
        days.iter()
            .map(|(day, cities)| {
                let year = if year {
                    format!(" {}", day.year())
                } else {
                    String::new()
                };
                let cities = spoken_list(cities, " and ");
                format!("{}{year} in {cities}", spoken_date(*day))
            })
            .collect()
    };
    Words {
        text: format!("Dates in {place}: {}.", listed(true).join("; ")),
        spoken: Some(format!("It's {}.", spoken_list(&listed(false), ", and "))),
        note: None,
    }
}

/// The weather at home or at a place: now, today, tomorrow, for the week or at one hour.
pub async fn weather(
    client: &Client,
    asked: WeatherAsked,
    setting: &Setting,
    found_home: &FoundHome,
) -> Result<Words, Failed> {
    let when = asked.when.as_deref().unwrap_or("now");
    if asked.hour.is_some() && when == "week" {
        return Err(say("weather", "week_hour", &[]));
    }
    let place = asked.place.trim_matches(is_space);
    let (point, named) = if place.is_empty() {
        home(client, &setting.home, found_home).await?
    } else {
        let found = find(client, place).await?;
        let named = place_named(place, &found.country, &found.city);
        ((found.latitude, found.longitude), named)
    };
    let units = (&setting.temperature_unit[..], &setting.wind_unit[..]);
    let forecast = weather::forecast(client, point, units, asked.hour.is_some())
        .await
        .map_err(|failed| no_retry(&failed))?;
    let report = Report {
        forecast: &forecast,
        place: &named,
        temperature_unit: units.0,
        wind_unit: units.1,
        details: asked.details,
    };
    match asked.hour {
        Some(hour) => report.hour(when, hour, setting.twelve_hour),
        None => report.weather(when),
    }
}

/// The home's point and the name to say for it. A home named like a region stays the city.
async fn home(
    client: &Client,
    home: &Home,
    found: &FoundHome,
) -> Result<((f64, f64), String), Failed> {
    let name = if home.place.is_empty() {
        "home"
    } else {
        &home.place
    };
    if let Some(point) = home.point {
        return Ok((point, name.to_owned()));
    }
    if home.place.is_empty() {
        return Err(say("weather", "no_home", &[]));
    }
    // Held while it is looked up: calls run side by side, and one look-up serves them all.
    let mut found = found.lock().await;
    if let Some((place, point)) = &*found
        && *place == home.place
    {
        return Ok((*point, name.to_owned()));
    }
    let place = geocoded(client, &home.place).await?;
    let point = (place.latitude, place.longitude);
    *found = Some((home.place.clone(), point));
    Ok((point, name.to_owned()))
}
