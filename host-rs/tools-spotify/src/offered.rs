//! Which operations there are and what each may be called with, for a caller that checks no
//! arguments itself, as `validate_args` in `jarvis/operations.py` does.

use jarvis_contracts::{Json, TEXTS};
use jarvis_program::pyjson::quoted;
use jarvis_tools_web::{facts::fill, text::is_space};
use serde::{Deserialize, Deserializer, de::Error as _};
use serde_json::{Map, Value};

use crate::{facts::FACTS, names::Item};

/// Characters of a text whose field names no limit.
const LONGEST: usize = 200;
const SAID: Json = TEXTS.at("argument");

#[derive(Deserialize)]
pub struct Operation {
    #[serde(deserialize_with = "in_order")]
    arguments: Vec<(String, Field)>,
    #[serde(default)]
    required: Vec<String>,
    /// Whether it finds what a request names before it runs.
    #[serde(default)]
    pub prepares: bool,
    /// Whether it changes nothing.
    #[serde(default)]
    pub reads: bool,
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "lowercase")]
enum Field {
    String {
        #[serde(default, rename = "minLength")]
        least: usize,
        #[serde(default = "longest", rename = "maxLength")]
        most: usize,
        #[serde(default, rename = "enum")]
        one_of: Vec<String>,
    },
    /// A number past an end of its range is brought to that end.
    Integer {
        minimum: i64,
        maximum: i64,
    },
    Boolean,
}

fn longest() -> usize {
    LONGEST
}

fn in_order<'de, D: Deserializer<'de>>(from: D) -> Result<Vec<(String, Field)>, D::Error> {
    let fields = Map::deserialize(from)?.into_iter();
    fields
        .map(|(name, field)| Ok((name, Field::deserialize(field).map_err(D::Error::custom)?)))
        .collect()
}

/// Whether an argument's name is one, as `named_plainly` in `jarvis/redact.py` judges it: letters,
/// `_` and `-`, with at most one number of up to three digits.
fn named_plainly(name: &str) -> bool {
    let is_letter = |c: char| c.is_ascii_alphabetic() || c == '_' || c == '-';
    let rest = name.trim_start_matches(is_letter);
    let after = rest.trim_start_matches(|c: char| c.is_ascii_digit());
    let digits = rest.len() - after.len();
    name.len() <= 60
        && rest.len() < name.len()
        && (rest.is_empty() || ((1..=3).contains(&digits) && after.chars().all(is_letter)))
}

/// The operation called `name`.
pub fn operation(name: &str) -> Option<&'static Operation> {
    FACTS.operations.get(name)
}

impl Operation {
    /// The arguments cleaned, or what is wrong with them.
    pub fn check(&self, args: &Value) -> Result<Item, String> {
        let Some(given) = args.as_object() else {
            return Err(SAID.at("no_object").words().to_owned());
        };
        let mut cleaned = Item::new();
        for (name, value) in given {
            let field = self.arguments.iter().find(|(known, _)| known == name);
            let Some((_, field)) = field else {
                let offered: Vec<_> = self
                    .arguments
                    .iter()
                    .map(|(known, _)| quoted(known))
                    .collect();
                let offered = if offered.is_empty() {
                    "none".to_owned()
                } else {
                    offered.join(", ")
                };
                // It may be logged, and the model can put anything in its place.
                let name = if named_plainly(name) {
                    format!(" {}", quoted(name))
                } else {
                    String::new()
                };
                let said = SAID.at("unknown").words();
                return Err(fill(said, &[("name", &name), ("offered", &offered)]));
            };
            cleaned.insert(name.clone(), field.check(name, value)?);
        }
        let missing = self
            .required
            .iter()
            .filter(|name| !cleaned.contains_key(*name));
        let missing: Vec<_> = missing.map(String::as_str).collect();
        if missing.is_empty() {
            Ok(cleaned)
        } else {
            let said = SAID.at("missing").words();
            Err(fill(said, &[("names", &missing.join(", "))]))
        }
    }
}

impl Field {
    fn check(&self, name: &str, value: &Value) -> Result<Value, String> {
        let wrong = |why: Json, with: (&str, &str)| fill(why.words(), &[("name", name), with]);
        let wrong_kind = |why| wrong(why, ("", ""));
        match self {
            Self::String {
                least,
                most,
                one_of,
            } => {
                let text = value.as_str();
                let text = text.ok_or_else(|| wrong_kind(SAID.at("text")))?;
                let text = text.trim_matches(is_space);
                let length = text.chars().count();
                if text.is_empty() && *least > 0 {
                    return Err(wrong_kind(SAID.at("empty")));
                }
                if length < *least {
                    return Err(wrong(SAID.at("short"), ("least", &least.to_string())));
                }
                if length > *most {
                    return Err(wrong(SAID.at("long"), ("most", &most.to_string())));
                }
                if !one_of.is_empty() && !one_of.iter().any(|known| known == text) {
                    let known: Vec<_> = one_of.iter().map(|known| quoted(known)).collect();
                    let known = format!("[{}]", known.join(", "));
                    return Err(wrong(SAID.at("one_of"), ("values", &known)));
                }
                Ok(text.into())
            }
            Self::Integer { minimum, maximum } => within(value, *minimum, *maximum)
                .map(Value::from)
                .ok_or_else(|| wrong_kind(SAID.at("whole"))),
            Self::Boolean if value.is_boolean() => Ok(value.clone()),
            Self::Boolean => Err(wrong_kind(SAID.at("yes_no"))),
        }
    }
}

/// A whole number, also one written as `3.0`, brought into its range.
#[expect(
    clippy::cast_possible_truncation,
    reason = "one past the range ends at its end"
)]
fn within(value: &Value, minimum: i64, maximum: i64) -> Option<i64> {
    let whole = || value.as_f64().filter(|number| number.fract() == 0.0);
    let number = value.as_i64().or_else(|| Some(whole()? as i64))?;
    Some(number.clamp(minimum, maximum))
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn every_operation_offered_is_one_there_is() {
        for name in FACTS.operations.keys() {
            assert!(crate::Spotify::knows(name), "{name}");
        }
    }

    /// As Python words it: a name that is none is not repeated.
    #[test]
    fn an_unknown_argument_is_named_only_when_it_is_a_name() {
        let volume = operation("spotify_set_volume").unwrap();
        for (name, told) in [
            ("loudness", " 'loudness'"),
            ("part2-of", " 'part2-of'"),
            ("tides?k=4711", ""),
            ("a1b2c3", ""),
            ("n12345", ""),
            ("", ""),
        ] {
            let mut args = json!({"percent": 10});
            args[name] = json!(1);
            let said = volume.check(&args).unwrap_err();
            assert_eq!(
                said,
                format!("unknown argument{told} (its arguments: 'percent')")
            );
        }
        assert!(named_plainly(&"a".repeat(60)) && !named_plainly(&"a".repeat(61)));
    }

    #[test]
    fn amounts_end_at_the_ends_of_their_range() {
        let volume = operation("spotify_set_volume").unwrap();
        for (given, percent) in [
            (json!(101), 100),
            (json!(-1), 0),
            (json!(40.0), 40),
            (json!(1e300), 100),
            (json!(u64::MAX), 100),
        ] {
            let checked = volume.check(&json!({"percent": given})).unwrap();
            assert_eq!(checked["percent"], percent);
        }
    }
}
