//! Calls that name no target: power, a volume.

#[cfg(feature = "host")]
use serde_json::Number;
use serde_json::{Map, Value};

use crate::{Side, amounts, owned};

/// Arguments of a call, by name.
type Args = Map<String, Value>;

/// The whole numbers among the arguments of a call.
fn numbers(args: &Args) -> impl Iterator<Item = (&String, i64)> + Clone {
    let numbers = args.iter();
    numbers.filter_map(|(key, value)| Some((key, value.as_i64()?)))
}

/// The other arguments.
fn others(args: &Args) -> impl Iterator<Item = (&String, &Value)> + Clone {
    args.iter().filter(|(_, value)| !value.is_i64())
}

/// Whether two numbers are equal, neither of them rounded.
#[cfg(feature = "host")]
fn equal(one: &Number, other: &Number) -> bool {
    let whole = |number: f64| {
        let fits = number.fract() == 0.0 && number.abs() < 2_f64.powi(63);
        fits.then_some(number as i64)
    };
    match (one.as_i64(), other.as_i64()) {
        (Some(one), Some(other)) => one == other,
        (Some(one), None) => other.is_f64() && other.as_f64().and_then(whole) == Some(one),
        (None, Some(_)) => equal(other, one),
        (None, None) => one == other,
    }
}

/// Whether two arguments are the same. In Python 1.0, 1 and true are.
fn same(side: Side, one: &Value, other: &Value) -> bool {
    #[cfg(feature = "host")]
    if side == Side::Host {
        let number = |value: &Value| match value {
            Value::Bool(yes) => Some(u8::from(*yes).into()),
            _ => value.as_number().cloned(),
        };
        return match (one, other) {
            (Value::Array(one), Value::Array(other)) => {
                let mut both = one.iter().zip(other);
                one.len() == other.len() && both.all(|(one, other)| same(side, one, other))
            }
            (Value::Object(one), Value::Object(other)) => {
                let find = |(key, one): (&String, &Value)| {
                    other.get(key).is_some_and(|other| same(side, one, other))
                };
                one.len() == other.len() && one.iter().all(find)
            }
            _ => match (number(one), number(other)) {
                (Some(one), Some(other)) => equal(&one, &other),
                _ => one == other,
            },
        };
    }
    let _ = side;
    one == other
}

/// Whether the user said what a call without a target does: each number, each choice and the name
/// of each switch that it turns on. A call with none of these holds nothing they could have said.
pub fn owns_effect(side: Side, args: &Args, owner: &str) -> bool {
    let mut choices = others(args).filter_map(|(key, value)| match value {
        Value::String(text) => Some(text.as_str()),
        Value::Bool(true) => Some(key.as_str()),
        _ => None,
    });
    let any = numbers(args).next().is_some() || choices.clone().next().is_some();
    if !any {
        return false;
    }
    let said = amounts(side, owner);
    numbers(args).all(|(_, number)| said.contains(&number))
        && choices.all(|choice| owned(side, choice, owner, true))
}

/// Whether a call only does again what one of `before` did: the same but for numbers that the user
/// said. A call without arguments changes nothing.
pub fn repeats(side: Side, args: &Args, before: &[Args], owner: &str) -> bool {
    if args.is_empty() {
        return true;
    }
    let said = amounts(side, owner);
    before.iter().any(|call| {
        let number = |(key, number): (&String, i64)| {
            said.contains(&number) || call.get(key).and_then(Value::as_i64) == Some(number)
        };
        let other = |(key, value): (&String, &Value)| {
            let earlier = call.get(key).filter(|earlier| !earlier.is_i64());
            earlier.is_some_and(|earlier| same(side, value, earlier))
        };
        others(call).count() == others(args).count()
            && others(args).all(other)
            && numbers(args).all(number)
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(feature = "host")]
    #[test]
    fn numbers_are_the_same_only_when_they_are_equal() {
        for (one, other, is) in [
            ("1", "1.0", true),
            ("true", "1.0", true),
            ("-0.0", "0", true),
            ("9007199254740993", "9007199254740992.0", false),
            ("9007199254740992", "9007199254740992.0", true),
            ("9223372036854775807", "9223372036854775808.0", false),
            ("18446744073709551615", "18446744073709551614", false),
            ("0.5", "0", false),
        ] {
            let read = |text: &str| serde_json::from_str::<Value>(&format!("[{text}]")).unwrap();
            assert_eq!(same(Side::Host, &read(one), &read(other)), is, "{one}");
            assert_eq!(same(Side::Host, &read(other), &read(one)), is, "{one}");
        }
    }

    #[test]
    fn every_shared_effect_is_whose_it_is() {
        let cases = include_str!("../../../contracts/cases/effects.json");
        let cases: Value = serde_json::from_str(cases).unwrap();
        let rows = |key: &str| cases[key].as_array().unwrap().iter();
        for side in [
            Side::Client,
            #[cfg(feature = "host")]
            Side::Host,
        ] {
            for case in rows("calls") {
                let words = case["words"].as_str().unwrap();
                let args = case["args"].as_object().unwrap();
                let before = case["before"].as_array().unwrap().iter();
                let before: Vec<Args> = before
                    .map(|call| call.as_object().unwrap().clone())
                    .collect();
                assert_eq!(owns_effect(side, args, words), case["said"], "{case}");
                assert_eq!(
                    repeats(side, args, &before, words),
                    case["repeats"],
                    "{case}"
                );
            }
            for case in rows("texts") {
                let text = |key: &str| case[key].as_str().unwrap();
                let owned = |all| owned(side, text("text"), text("words"), all);
                assert_eq!(
                    (owned(false), owned(true)),
                    (case["half"] == true, case["all"] == true),
                    "{case}"
                );
            }
        }
    }
}
