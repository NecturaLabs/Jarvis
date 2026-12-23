//! A definition with its places filled in, as `contracts/README.md` says.
//!
//! `{name}` is given by whoever asks and `{file.path}` stands in another contract.

use jarvis_program::python::text_of;
use serde_json::{Map, Value};

use crate::contract::elsewhere;

pub type Given = Map<String, Value>;

/// Fields whose text may be written in pieces.
const TEXTS: [&str; 2] = ["description", "first_note"];

/// `value` filled in, and nothing when its condition does not hold. An error is the name that lacks.
pub fn filled(value: &Value, given: &Given) -> Result<Option<Value>, String> {
    Ok(Some(match value {
        Value::String(text) => of_text(text, given)?,
        Value::Array(items) => of_list(items, given)?,
        Value::Object(fields) => return of_object(fields, given),
        other => other.clone(),
    }))
}

/// Every field of an object filled in.
pub fn fields<'a>(
    raw: impl IntoIterator<Item = (&'a String, &'a Value)>,
    given: &Given,
) -> Result<Map<String, Value>, String> {
    let mut made = Map::new();
    for (name, value) in raw {
        let Some(mut value) = filled(value, given)? else {
            continue;
        };
        if TEXTS.contains(&name.as_str())
            && let Value::Array(pieces) = &value
        {
            value = pieces.iter().map(text_of).collect::<String>().into();
        }
        made.insert(name.clone(), value);
    }
    Ok(made)
}

fn of_object(raw: &Map<String, Value>, given: &Given) -> Result<Option<Value>, String> {
    if let Some(when) = raw.get("$when")
        && !holds(when, given)?
    {
        return Ok(None);
    }
    if let Some(said) = raw.get("$say") {
        return filled(said, given);
    }
    let kept = raw.iter().filter(|(name, _)| *name != "$when");
    Ok(Some(fields(kept, given)?.into()))
}

/// Whether a flag holds, or all of a list. One after `!` must not.
fn holds(when: &Value, given: &Given) -> Result<bool, String> {
    let flags = when
        .as_array()
        .map_or(std::slice::from_ref(when), Vec::as_slice);
    for flag in flags {
        let flag = flag.as_str().unwrap_or_default();
        let (name, wanted) = flag
            .strip_prefix('!')
            .map_or((flag, true), |name| (name, false));
        let value = given.get(name).ok_or(name)?;
        if jarvis_program::python::holds(value) != wanted {
            return Ok(false);
        }
    }
    Ok(true)
}

fn of_list(items: &[Value], given: &Given) -> Result<Value, String> {
    let mut made = Vec::new();
    for item in items {
        let spread = item
            .as_str()
            .and_then(|text| text.strip_prefix("{*")?.strip_suffix('}'));
        match spread {
            Some(name) => match value_of(name, given)? {
                Value::Array(all) => made.extend(all),
                other => made.push(other),
            },
            None => made.extend(filled(item, given)?),
        }
    }
    Ok(made.into())
}

fn of_text(text: &str, given: &Given) -> Result<Value, String> {
    let mut made = String::new();
    let mut rest = text;
    while let Some(at) = rest.find('{') {
        made.push_str(&rest[..at]);
        rest = &rest[at..];
        match place(rest) {
            // A text that is one place and no more is its value, a number or a list as well.
            Some(name) if name.len() + 2 == text.len() => return value_of(name, given),
            Some(name) => {
                made.push_str(&text_of(&value_of(name, given)?));
                rest = &rest[name.len() + 2..];
            }
            None => {
                made.push('{');
                rest = &rest[1..];
            }
        }
    }
    Ok((made + rest).into())
}

/// The name of the place that `text` begins with.
fn place(text: &str) -> Option<&str> {
    let name = text.strip_prefix('{')?.split_once('}')?.0;
    let mut letters = name.bytes();
    let first = letters
        .next()
        .is_some_and(|first| first.is_ascii_lowercase() || first == b'_');
    let is_name = |letter: u8| letter.is_ascii_alphanumeric() || matches!(letter, b'_' | b'.');
    (first && letters.all(is_name)).then_some(name)
}

/// Of an object in another contract, its names.
fn value_of(name: &str, given: &Given) -> Result<Value, String> {
    let value = if name.contains('.') {
        elsewhere(name)
    } else {
        given.get(name)
    };
    Ok(match value.ok_or(name)? {
        Value::Object(fields) => fields.keys().map(String::as_str).collect(),
        value => value.clone(),
    })
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    fn made(value: &Value, given: &Value) -> Result<Option<Value>, String> {
        filled(value, given.as_object().unwrap())
    }

    /// Python fills in the same cases (`tests/test_operation_cases.py`).
    #[test]
    fn a_definition_is_filled_in_as_the_cases_say() {
        for case in crate::cases()["filled"].as_array().unwrap() {
            let made = made(&case["raw"], &case["given"]);
            assert_eq!(made, Ok(Some(case["is"].clone())), "{}", case["raw"]);
        }
    }

    #[test]
    fn a_name_that_lacks_is_an_error() {
        for raw in [
            json!("{gone}"),
            json!({"$when": "!gone"}),
            json!("a {limits.gone} b"),
        ] {
            assert!(made(&raw, &json!({})).unwrap_err().ends_with("gone"));
        }
    }
}
