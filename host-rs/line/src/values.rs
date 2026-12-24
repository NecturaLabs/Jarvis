//! What a value on the line may be, by the `type` its argument has in `contracts/jarvisctl.json`.

use std::{borrow::Cow, env, path::Path};

use jarvis_settings::{
    definition::DEFINITION,
    words::{quoted, strip},
};

use crate::LINE;

/// How speech is slowed or sped up without a limit in the definition of the settings.
const SPEED: &str = "audio.speech_speed";
const DAY_S: i64 = 86_400;

/// A value as its argument has it, or why it is none.
pub(crate) fn read<'a>(kind: &str, value: &'a str) -> Result<Cow<'a, str>, String> {
    let same = || Ok(value.into());
    match kind {
        "int" => match whole(value) {
            Some(number) => Ok(number.to_string().into()),
            None => Err(format!("invalid int value: {}", quoted(value))),
        },
        "count" => match whole(value) {
            Some(count @ 1..) => Ok(count.to_string().into()),
            _ => Err(format!("not a count of at least 1: {}", quoted(value))),
        },
        "days" => {
            let is_number = value.bytes().all(|byte| byte.is_ascii_digit());
            match value.parse::<u32>() {
                Ok(1..) if is_number => same(),
                _ => {
                    let value = quoted(value);
                    Err(format!("{value} is not a number of days, one or more"))
                }
            }
        }
        "lower" => Ok(value.to_lowercase().into()),
        // `.` is the folder the command runs in, and an empty path stays one.
        "path" if !value.is_empty() && Path::new(value).components().all(is_here) => {
            let here = env::current_dir().ok();
            let here = here.and_then(|here| here.into_os_string().into_string().ok());
            Ok(here.map_or(value.into(), Cow::Owned))
        }
        "span" => match seconds(value) {
            Some(_) => same(),
            None => Err(format!(
                "--since takes a number and a unit, like 30m, 2h or 1d, not {}",
                quoted(value)
            )),
        },
        "speed" => {
            let limits = DEFINITION.settings.at(SPEED).map(|speed| &speed.limits);
            let (least, most) = limits
                .and_then(|of| Some((of.min?, of.max?)))
                .unwrap_or((0.0, f64::MAX));
            match strip(value).parse::<f64>() {
                Ok(speed) if (least..=most).contains(&speed) => Ok(strip(value).into()),
                _ => Err(format!("a speed from {least} to {most}, such as 1.25")),
            }
        }
        "app_names" => named(value, "").ok_or_else(|| LINE.said["app_names"].clone()),
        "wake_names" => {
            named(value, &LINE.shown.wake_suffix).ok_or_else(|| LINE.said["wake_names"].clone())
        }
        _ => same(),
    }
}

/// A whole number, also one with `_` between its digits, as in `10_000`.
fn whole(value: &str) -> Option<i64> {
    let value = strip(value);
    let digits = value.strip_prefix(['+', '-']).unwrap_or(value);
    if digits.split('_').any(str::is_empty) {
        return None;
    }
    value.replace('_', "").parse().ok()
}

fn is_here(part: std::path::Component<'_>) -> bool {
    part == std::path::Component::CurDir
}

/// The names in a list with commas, each without `suffix`. `None` when one is empty.
fn named(value: &str, suffix: &str) -> Option<Cow<'static, str>> {
    let names = value.split(',').map(strip);
    let names = names.map(|name| name.strip_suffix(suffix).unwrap_or(name));
    let names: Vec<_> = names.collect();
    let is_right = names.iter().all(|name| !name.is_empty());
    is_right.then(|| names.join(",").into())
}

/// `30m`, `2h` or `1d` in seconds. `None` for anything else, and for one that is longer than time.
pub fn seconds(span: &str) -> Option<i64> {
    let span = strip(span);
    let (at, unit) = span.char_indices().next_back()?;
    let unit = match unit.to_ascii_lowercase() {
        's' => 1,
        'm' => 60,
        'h' => 3600,
        'd' => DAY_S,
        _ => return None,
    };
    let number = strip(&span[..at]);
    let is_number = number.bytes().all(|byte| byte.is_ascii_digit());
    let seconds = number.parse::<i64>().ok().filter(|_| is_number)?;
    seconds.checked_mul(unit).filter(|&seconds| seconds > 0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_whole_number_is_read_as_python_reads_it() {
        for (text, number) in [("1_0", 10), (" -5 ", -5), ("+07", 7)] {
            assert_eq!(whole(text), Some(number));
        }
        for text in ["", "_1", "1_", "1__0", "+", "1.0", "--1", "x"] {
            assert_eq!(whole(text), None, "{text}");
        }
    }
}
