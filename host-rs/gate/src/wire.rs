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

/// What Python compares with its own decision: whether the call runs, and what the model would read.
pub fn beside(asked: Value) -> Value {
    let decision = answer(asked, b"");
    let text = decision
        .refusal
        .as_ref()
        .map_or("", |refusal| &refusal.text);
    json!({"runs": decision.runs(), "text": text})
}
