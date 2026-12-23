//! The key of the model server: a random one here, the backend's on another computer.

use std::io;

use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use jarvis_program::pyjson;
use jarvis_settings::words::strip;
use serde_json::{Value, json};

use crate::{
    files,
    place::Place,
    python::lines,
    strata::{Role, Strata},
};

/// The variable the key has in the file systemd reads for the server.
const VARIABLE: &str = "STRATA_API_KEY";
/// The longest key.
const LONGEST: usize = 4096;
/// The most that setup reads of what it is given: a whole key file.
pub const MOST_GIVEN: usize = 65_536;

/// The first line that names the key gives it. In quotes it is read without them, as systemd does.
fn named(text: &str) -> Option<&str> {
    lines(text).into_iter().find_map(|line| {
        let (name, value) = line.split_once('=')?;
        let value = strip(value);
        let bare = ["'", "\""].iter().find_map(|quote| {
            value
                .strip_prefix(quote)
                .and_then(|rest| rest.strip_suffix(quote))
        });
        let value = bare.unwrap_or(value);
        (strip(name) == VARIABLE && !value.is_empty()).then_some(value)
    })
}

/// A key that can be sent, alone or with the variable's name before it.
fn sendable(text: &str) -> Option<String> {
    let text = strip(text);
    let key = text
        .strip_prefix(VARIABLE)
        .and_then(|rest| rest.strip_prefix('='))
        .unwrap_or(text);
    let bare = key.trim_end_matches('=');
    let plain = |byte: u8| byte.is_ascii_alphanumeric() || b"-._~+/".contains(&byte);
    let fits = key.len() <= LONGEST && !bare.is_empty() && bare.bytes().all(plain);
    fits.then(|| key.to_owned())
}

/// The key in what setup is given: the backend's whole key file, where it may stand among other
/// lines, or the key alone.
pub fn given(text: &str) -> Option<String> {
    if text.chars().count() > MOST_GIVEN {
        return None;
    }
    if let Some(key) = named(text) {
        return sendable(key);
    }
    let mut full = lines(text)
        .into_iter()
        .filter(|line| !strip(line).is_empty());
    let first = full.next()?;
    if full.next().is_some() {
        return None;
    }
    sendable(first)
}

/// The key for the server `strata` names. That of another computer is only for the address it was
/// given for, so that a changed setting cannot send it elsewhere.
///
/// # Errors
///
/// The file is not the user's own private one, or not what Jarvis writes.
pub fn read(strata: &Strata, place: &Place) -> io::Result<Option<String>> {
    let text = files::read_private(&strata.key_file(place))?;
    if strata.mode != Role::Remote {
        return Ok(text.as_deref().and_then(named).map(str::to_owned));
    }
    let Some(text) = text else {
        return Ok(None);
    };
    let held: Value = serde_json::from_str(&text)?;
    let same = held["url"] == *strata.far_address();
    let key = held["key"].as_str().filter(|_| same);
    Ok(key.and_then(sendable))
}

/// Keeps the key of the server on another computer.
///
/// # Errors
///
/// The file cannot be written.
pub fn keep(key: &str, strata: &Strata, place: &Place) -> io::Result<()> {
    let held = json!({"key": key, "url": strata.far_address()});
    files::write_private(&strata.key_file(place), &pyjson::indented(&held))
}

/// Makes a key for the server here, unless its file has one. The other lines of the file stay.
///
/// # Errors
///
/// The file is not the user's own private one, or cannot be written.
pub fn ensure(strata: &Strata, place: &Place) -> io::Result<()> {
    let path = strata.key_file(place);
    let text = files::read_private(&path)?.unwrap_or_default();
    if named(&text).is_some() {
        return Ok(());
    }
    let mut chance = [0; 32];
    getrandom::fill(&mut chance).map_err(io::Error::other)?;
    let key = format!("{VARIABLE}={}", URL_SAFE_NO_PAD.encode(chance));
    let names_it = |line: &str| strip(line.split('=').next().unwrap_or_default()) == VARIABLE;
    let mut kept = lines(&text);
    kept.retain(|line| !names_it(line));
    kept.push(&key);
    files::write_private(&path, &(kept.join("\n") + "\n"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_key_is_found_as_systemd_finds_it() {
        for (text, key) in [
            ("A=1\n STRATA_API_KEY = 'a b' \n", Some("a b")),
            ("STRATA_API_KEY=\nSTRATA_API_KEY=\"x\"\n", Some("x")),
            ("STRATA_API_KEY=\"\"\n", None),
            ("STRATA_API_KEY='x\"\n", Some("'x\"")),
            ("STRATA_API_KEY='\n", Some("'")),
            ("STRATA_API_KEY", None),
        ] {
            assert_eq!(named(text), key, "{text}");
        }
    }

    #[test]
    fn only_a_key_that_fits_in_a_header_is_sent() {
        for (text, fits) in [
            ("abc", true),
            (" STRATA_API_KEY=a.b~c+/d-_== ", true),
            ("a=b", false),
            ("=", false),
            ("é", false),
            ("a\nb", false),
        ] {
            assert_eq!(sendable(text).is_some(), fits, "{text}");
        }
        assert!(sendable(&"a".repeat(LONGEST)).is_some());
        assert!(sendable(&"a".repeat(LONGEST + 1)).is_none());
    }
}
