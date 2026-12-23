//! The check of a call's arguments against the tool's schema. The model reads what is wrong with them.

use jarvis_program::{
    pyjson::{quoted, repr},
    python::text_of,
};
use jarvis_settings::words::strip;
use regex::Regex;
use serde_json::{Map, Number, Value};

use crate::{contract::elsewhere, operation::Operation};

/// Characters of a text whose schema names no limit.
const LONGEST: u64 = 200;
/// Items of a list whose schema names no limit.
const MOST_ITEMS: u64 = 10;
/// Either end of a number whose schema names none.
const LARGEST: i64 = i32::MAX as i64;

impl Operation {
    /// The arguments of a call cleaned, with the defaults of those it leaves out, or what is wrong with
    /// them. The agent's own arguments are left out.
    pub fn check(&self, args: &Value) -> Result<Map<String, Value>, String> {
        let given = args.as_object().ok_or_else(|| said("no_object", &[]))?;
        let mut cleaned = Map::new();
        for (name, value) in given {
            if self.agent_arguments().any(|own| own == name) {
                continue;
            }
            let Some(spec) = self.argument(name) else {
                return Err(self.unknown(name));
            };
            let named = |names: &[String]| names.contains(name);
            let how = How {
                is_verbatim: named(&self.verbatim),
                clamps: named(&self.clamped),
            };
            cleaned.insert(name.clone(), checked(name, spec, value, how)?);
        }
        let missing = missing(&self.parameters, &cleaned);
        if !missing.is_empty() {
            return Err(said("missing", &[("names", &missing)]));
        }
        for (name, spec) in self.arguments() {
            if let Some(usual) = spec.get("default")
                && !cleaned.contains_key(name)
            {
                cleaned.insert(name.clone(), usual.clone());
            }
        }
        Ok(cleaned)
    }

    /// Which arguments there are, so that the model need not guess again.
    fn unknown(&self, name: &str) -> String {
        let offered: Vec<_> = self.arguments().map(|(name, _)| quoted(name)).collect();
        let offered = match offered.join(", ") {
            none if none.is_empty() => "none".to_owned(),
            offered => offered,
        };
        // It may be logged, and the model can put anything in its place.
        let name = match jarvis_secrets::is_plain_name(name) {
            true => format!(" {}", quoted(name)),
            false => String::new(),
        };
        said("unknown", &[("name", &name), ("offered", &offered)])
    }
}

/// How the value of one argument is taken.
#[derive(Clone, Copy, Default)]
struct How {
    is_verbatim: bool,
    clamps: bool,
}

/// A sentence of `argument` in `contracts/texts.json`.
fn said(name: &str, with: &[(&str, &str)]) -> String {
    let words = elsewhere(&format!("texts.argument.{name}")).and_then(Value::as_str);
    let words = words.expect("every sentence is in the contract");
    jarvis_program::words::fill(words, with)
}

fn missing(spec: &Value, cleaned: &Map<String, Value>) -> String {
    let required = spec["required"].as_array().into_iter().flatten();
    let required = required.filter_map(Value::as_str);
    let missing: Vec<_> = required
        .filter(|name| !cleaned.contains_key(*name))
        .collect();
    missing.join(", ")
}

fn checked(name: &str, spec: &Value, value: &Value, how: How) -> Result<Value, String> {
    match spec["type"].as_str().unwrap_or_default() {
        "string" => text(name, spec, value, how),
        "integer" => whole(name, spec, value, how),
        "number" => number(name, spec, value, how),
        "boolean" if value.is_boolean() => Ok(value.clone()),
        "boolean" => Err(said("yes_no", &[("name", name)])),
        "array" => list(name, spec, value),
        "object" => object(name, spec, value),
        _ => Err(format!("{name} has an unsupported type")),
    }
}

fn text(name: &str, spec: &Value, value: &Value, how: How) -> Result<Value, String> {
    let named = |sentence| said(sentence, &[("name", name)]);
    let text = value.as_str().ok_or_else(|| named("text"))?;
    let text = if how.is_verbatim { text } else { strip(text) };
    let limit = |rule: &str, usual| spec.get(rule).and_then(Value::as_u64).unwrap_or(usual);
    let (least, most) = (limit("minLength", 0), limit("maxLength", LONGEST));
    let length = text.chars().count() as u64;
    if least > 0 && strip(text).is_empty() {
        return Err(named("empty"));
    }
    if length < least {
        return Err(said(
            "short",
            &[("name", name), ("least", &least.to_string())],
        ));
    }
    if length > most {
        return Err(said("long", &[("name", name), ("most", &most.to_string())]));
    }
    if let Some(known) = spec.get("enum")
        && !known
            .as_array()
            .is_some_and(|known| known.iter().any(|one| one == text))
    {
        return Err(said(
            "one_of",
            &[("name", name), ("values", &text_of(known))],
        ));
    }
    if let Some(pattern) = spec.get("pattern").and_then(Value::as_str)
        && !is_whole(pattern, text)
    {
        return Err(format!("{name} must match the pattern {pattern}"));
    }
    Ok(text.into())
}

/// Whether a pattern matches all of a text.
fn is_whole(pattern: &str, text: &str) -> bool {
    Regex::new(&format!(r"\A(?:{pattern})\z")).is_ok_and(|pattern| pattern.is_match(text))
}

fn whole(name: &str, spec: &Value, value: &Value, how: How) -> Result<Value, String> {
    let wrong = || said("whole", &[("name", name)]);
    let end = |rule: &str, usual| spec.get(rule).and_then(Value::as_i64).unwrap_or(usual);
    let (low, high) = (end("minimum", -LARGEST), end("maximum", LARGEST));
    let number = match value.as_i64() {
        Some(number) => number,
        None => {
            // One that is too large for an `i64` is as far outside of every range.
            let number = value.as_f64().filter(|number| number.fract() == 0.0);
            #[expect(
                clippy::cast_possible_truncation,
                reason = "it ends at the end of the range"
            )]
            let number = number.ok_or_else(wrong)? as i64;
            number
        }
    };
    let within = number.clamp(low, high);
    if within != number && !how.clamps {
        return Err(outside(name, spec));
    }
    Ok(within.into())
}

fn number(name: &str, spec: &Value, value: &Value, how: How) -> Result<Value, String> {
    let number = value.as_f64().filter(|number| number.is_finite());
    let number = number.ok_or_else(|| format!("{name} must be a number"))?;
    #[expect(
        clippy::cast_precision_loss,
        reason = "it is far below what a float holds"
    )]
    let end = |rule: &str, usual: i64| {
        spec.get(rule)
            .and_then(Value::as_f64)
            .unwrap_or(usual as f64)
    };
    let within = number.clamp(end("minimum", -LARGEST), end("maximum", LARGEST));
    #[expect(clippy::float_cmp, reason = "a number within the range is not touched")]
    if within != number && !how.clamps {
        return Err(outside(name, spec));
    }
    Ok(Number::from_f64(within).map_or(Value::Null, Value::Number))
}

fn outside(name: &str, spec: &Value) -> String {
    let end = |rule: &str, usual: i64| match spec.get(rule) {
        Some(Value::Number(end)) if end.is_f64() => repr(end.as_f64().unwrap_or_default()),
        Some(end) => end.to_string(),
        None => usual.to_string(),
    };
    let (low, high) = (end("minimum", -LARGEST), end("maximum", LARGEST));
    format!("{name} must be between {low} and {high}")
}

fn list(name: &str, spec: &Value, value: &Value) -> Result<Value, String> {
    // A model sometimes sends a list as its JSON text.
    let read = value.as_str().filter(|text| strip(text).starts_with('['));
    let read: Option<Value> = read.and_then(|text| serde_json::from_str(text).ok());
    let items = read.as_ref().unwrap_or(value).as_array();
    let items = items.ok_or_else(|| format!("{name} must be a list"))?;
    let limit = |rule: &str, usual| spec.get(rule).and_then(Value::as_u64).unwrap_or(usual);
    let (count, least) = (items.len() as u64, limit("minItems", 0));
    if count < least {
        return Err(format!("{name} needs at least {least} item(s)"));
    }
    if count > limit("maxItems", MOST_ITEMS) {
        return Err(format!("{name} has too many items"));
    }
    let of = &spec["items"];
    if !matches!(
        of["type"].as_str(),
        Some("string" | "integer" | "boolean" | "object")
    ) {
        return Err(format!("{name} has an unsupported type"));
    }
    let item = |(at, item)| checked(&format!("{name}[{}]", at + 1), of, item, How::default());
    items.iter().enumerate().map(item).collect()
}

/// An item of a list, which has only the names its schema has.
fn object(name: &str, spec: &Value, value: &Value) -> Result<Value, String> {
    let given = value
        .as_object()
        .ok_or_else(|| format!("{name} must be an object"))?;
    let mut cleaned = Map::new();
    for (key, item) in given {
        let known = spec["properties"].get(key);
        let known = known.ok_or_else(|| format!("{name} has an unknown key {}", quoted(key)))?;
        let item = checked(&format!("{name}.{key}"), known, item, How::default())?;
        cleaned.insert(key.clone(), item);
    }
    let missing = missing(spec, &cleaned);
    if missing.is_empty() {
        Ok(cleaned.into())
    } else {
        Err(format!("{name} is missing {missing}"))
    }
}

#[cfg(test)]
mod tests {
    use jarvis_program::pyjson::dumps;
    use serde_json::json;

    use super::*;
    use crate::{
        contract::{Defined, Rule},
        reading::Given,
    };

    /// Python checks the same calls (`tests/test_operation_cases.py`).
    #[test]
    fn a_call_is_checked_as_the_cases_say() {
        let raw = Box::leak(Box::new(
            crate::cases()["tool"].as_object().unwrap().clone(),
        ));
        let rule = Rule::default();
        let (name, raw) = ("a_test", &*raw);
        let tool = Operation::of(&Defined { name, raw, rule }, &Given::new()).unwrap();
        for case in crate::cases()["checked"].as_array().unwrap() {
            let args = &case["args"];
            let said = match tool.check(args) {
                Ok(clean) => {
                    let summary = tool.summary(&clean);
                    json!({"args": args, "is": clean, "summary": summary})
                }
                Err(why) => json!({"args": args, "refused": why}),
            };
            assert_eq!(dumps(&said), dumps(case));
        }
    }
}
