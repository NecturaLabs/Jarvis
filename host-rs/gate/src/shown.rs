//! What the audit log keeps of a call.

use jarvis_program::pyjson;
use jarvis_settings::words;
use serde_json::{Value, json};
use sha2::{Digest as _, Sha256};

use crate::{Args, Tool, facts::FACTS};

fn hex(digest: &[u8]) -> String {
    digest.iter().map(|byte| format!("{byte:02x}")).collect()
}

pub fn sha256(text: &str) -> String {
    hex(&Sha256::digest(text.as_bytes()))
}

/// `str(value)`.
pub fn text(value: &Value) -> String {
    words::shown(value, |_| None)
}

/// The argument that holds words a tool types into a page.
fn typing<'a>(tool: &str, args: &'a Args) -> Option<(&'static str, &'a Value)> {
    let key = FACTS.tools.typing.get(tool)?;
    args.get(key).map(|value| (key.as_str(), value))
}

/// The identity of one exact action. Of words typed into a page only `salt` tells them, as they may be a
/// password that a digest would let others guess.
pub fn digest(tool: &str, args: &Args, salt: &[u8]) -> String {
    let mut args = args.clone();
    if let Some((key, value)) = typing(tool, &args) {
        let mut hidden = Sha256::new();
        hidden.update(salt);
        hidden.update(text(value).as_bytes());
        args.insert(key.into(), hex(&hidden.finalize()).into());
    }
    sha256(&pyjson::canonical(&json!({"op": tool, "args": args})))
}

/// A digest and a length in place of an argument.
pub fn digested(value: &Value) -> Value {
    let text = text(value);
    json!({"sha256": sha256(&text), "chars": text.chars().count()})
}

/// The arguments as they are kept: a digest and a length for each one that is not kept whole.
pub fn kept(tool: &Tool, args: &Args) -> Args {
    let mut args = args.clone();
    if !args.contains_key(&FACTS.tools.asked)
        && !tool.typed_words
        && let Some((key, _)) = typing(&tool.name, &args)
    {
        args.insert(key.into(), FACTS.tools.typed.clone().into());
    }
    for (name, value) in &mut args {
        if tool.hashed.contains(name) || tool.withheld.contains(name) {
            *value = digested(value);
        }
    }
    args
}
