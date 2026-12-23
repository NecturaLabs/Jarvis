//! The gate as Python asks it: a call in, whether it runs out. All of it must be there and readable, or
//! the call does not run.

use serde_json::{Value, json};

use crate::{Call, Decision, decide};

/// Whether a value holds a number that no whole number here can, which would be compared as another.
fn is_too_large(value: &Value) -> bool {
    match value {
        Value::Number(number) => {
            !number.is_i64()
                && number
                    .as_f64()
                    .is_none_or(|number| number.abs() >= 2_f64.powi(63))
        }
        Value::Array(items) => items.iter().any(is_too_large),
        Value::Object(items) => items.values().any(is_too_large),
        _ => false,
    }
}

/// Reads a call and decides about it. One that cannot be read is refused.
pub fn answer(asked: Value, salt: &[u8]) -> Decision {
    let args = [&asked["args"], &asked["bound"], &asked["request"]["before"]];
    if args.into_iter().any(is_too_large) {
        return Decision::unanswered();
    }
    match serde_json::from_value::<Call>(asked) {
        Ok(call) => decide(&call, salt),
        Err(_) => Decision::unanswered(),
    }
}

/// The answer in JSON.
pub fn said(decision: &Decision) -> Value {
    json!({
        "runs": decision.runs(),
        "reason": decision.reason,
        "refusal": decision.refusal,
        "lines": decision.lines,
    })
}

/// What Python is told, which writes the lines into its log. They come without the arguments and their
/// digest: Python may bind more to a call, and it hides the words typed into a page in its own way.
pub fn told(asked: Value) -> Value {
    let mut decision = answer(asked, b"");
    let lines = decision.lines.iter_mut().filter_map(Value::as_object_mut);
    for line in lines {
        line.remove("args");
        line.remove("action");
    }
    let mut told = said(&decision);
    told.as_object_mut().map(|told| told.remove("reason"));
    told
}
