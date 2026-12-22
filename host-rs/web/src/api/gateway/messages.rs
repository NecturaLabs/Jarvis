//! The messages of a computer's call, made anew from what each may hold.
//!
//! The model server may open a path or an address in a message by itself, on the owner's PC and
//! network. So a picture is here as its own bytes, and nothing unknown goes on. `gateway.py` has the
//! same rules, and `contracts/cases/model_calls.json` what both make of a call.

use jarvis_contracts::{Json, LIMITS};
use serde_json::value::RawValue;

use super::calls::put;
use crate::api::known::{Known, all};

const CALL: Json = LIMITS.at("model_call");
const FIELDS: [&str; 6] = CALL.at("message_fields").list();
/// The pictures a model may be shown.
const PICTURES: [&str; 4] = LIMITS.at("model_call").at("pictures").list();

/// Writes the messages of `raw` to `sent`. False when they are none, or one holds what it may not.
pub fn put_messages(sent: &mut String, raw: &RawValue) -> bool {
    let start = sent.len();
    let separator = |sent: &mut String| {
        if sent.len() > start {
            sent.push(',');
        }
    };
    let is_good = all(raw, |message| {
        separator(sent);
        put_message(sent, message).is_some()
    });
    is_good && sent.len() > start
}

fn put_message(sent: &mut String, raw: &RawValue) -> Option<()> {
    let message = Known::read(raw.get().as_bytes(), &FIELDS).ok()?;
    sent.push('{');
    for (name, value) in message.fields {
        let is_good = match (value.get().as_bytes()[0], name) {
            (b'n', _) => true,
            (b'"', name) => name != "tool_calls",
            (b'[', "content") => all(value, |part| is_part(part).unwrap_or(false)),
            (b'[', "tool_calls") => all(value, |call| call.get().starts_with('{')),
            _ => false,
        };
        if !is_good {
            return None;
        }
        put(sent, name, value.get());
    }
    sent.push('}');
    Some(())
}

/// Whether it is a text, or a picture that is here itself, and nothing more.
fn is_part(raw: &RawValue) -> Option<bool> {
    let part = Known::read(raw.get().as_bytes(), &["type", "text", "image_url"]).ok()?;
    let words = |raw: &RawValue| serde_json::from_str::<String>(raw.get()).ok();
    let is_one = !part.more && part.fields.len() == 2;
    Some(match words(part.get("type")?)?.as_str() {
        "text" => is_one && part.get("text")?.get().starts_with('"'),
        "image_url" => {
            let picture = part.get("image_url")?.get().as_bytes();
            let picture = Known::read(picture, &["url"]).ok()?;
            is_one && !picture.more && is_picture(&words(picture.get("url")?)?)
        }
        _ => false,
    })
}

fn is_picture(address: &str) -> bool {
    let kind = address
        .strip_prefix("data:image/")
        .and_then(|rest| rest.split_once(";base64,"));
    kind.is_some_and(|(kind, _)| PICTURES.contains(&kind))
}
