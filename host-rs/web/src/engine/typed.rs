//! A model's message as it is kept: without a password that one of its calls types into a page.
//! `untyped_call` and `untyped_message` of `jarvis/redact.py` in Rust.

use jarvis_program::pyjson::dumps;
use jarvis_secrets::typed::{TYPED, types, untyped};
use jarvis_tools_web::service::json as read_json;
use serde_json::Value;

/// The arguments of a call. They are text, as the model wrote them, or read already.
pub fn arguments(function: &Value) -> Value {
    let given = &function["arguments"];
    let Some(tool) = function["name"].as_str().filter(|tool| types(tool)) else {
        return given.clone();
    };
    match given {
        Value::Object(given) => {
            let mut given = given.clone();
            untyped(tool, &mut given);
            given.into()
        }
        Value::String(text) => match read_json(text.as_bytes()) {
            Some(Value::Object(mut read)) => {
                untyped(tool, &mut read);
                dumps(&read.into()).into()
            }
            _ => TYPED.into(),
        },
        _ => TYPED.into(),
    }
}

/// Whether a call of the message types into a page.
pub fn has_typed(message: &Value) -> bool {
    let mut calls = message["tool_calls"].as_array().into_iter().flatten();
    calls.any(|call| call["function"]["name"].as_str().is_some_and(types))
}

pub fn message(message: &Value) -> Value {
    let mut kept = message.clone();
    if !has_typed(message) {
        return kept;
    }
    if let Some(calls) = kept["tool_calls"].as_array_mut() {
        calls.retain(Value::is_object);
        for call in calls {
            let shown = arguments(&call["function"]);
            if !call["function"].is_object() {
                call["function"] = Value::Object(serde_json::Map::new());
            }
            call["function"]["arguments"] = shown;
        }
    }
    kept
}
