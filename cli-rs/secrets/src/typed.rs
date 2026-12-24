//! What the model types into a page. It may be a password, and the call does not say so. Until the page
//! was asked nobody knows, so nothing that is kept or shown holds the words.
//!
//! `untyped` and `typed` of `packages/jarvis/src/jarvis/redact.py` hold the same rule for Python.

use std::{
    collections::VecDeque,
    hash::{BuildHasher as _, RandomState},
    sync::{LazyLock, Mutex, MutexGuard, PoisonError},
};

use serde_json::{Map, Value};

/// What stands in their place.
pub const TYPED: &str = "[typed words]";
/// The tools that type, each with the argument that holds the words.
const TYPING: [(&str, &str); 1] = [("browser_act", "text")];
/// How many typed words are known at once.
const MOST: usize = 500;

/// Whether words were typed as a password, the oldest first. The words are not kept, only a number
/// that means nothing to another process.
static KNOWN: Mutex<VecDeque<(u64, bool)>> = Mutex::new(VecDeque::new());
static NUMBERS: LazyLock<RandomState> = LazyLock::new(RandomState::new);

fn known() -> MutexGuard<'static, VecDeque<(u64, bool)>> {
    KNOWN.lock().unwrap_or_else(PoisonError::into_inner)
}

fn number(words: &Value) -> u64 {
    let other;
    let words = if let Value::String(words) = words {
        words
    } else {
        other = words.to_string();
        &other
    };
    NUMBERS.hash_one(words.trim())
}

fn typing(tool: &str) -> Option<&'static str> {
    let typing = TYPING.iter().find(|(name, _)| *name == tool);
    typing.map(|(_, argument)| *argument)
}

/// Whether a tool types what the model gives it.
pub fn types(tool: &str) -> bool {
    typing(tool).is_some()
}

/// Notes what the page said that a call typed into: whether it was a password. One stays one.
pub fn typed(tool: &str, arguments: &Map<String, Value>, is_password: bool) {
    let Some(words) = typing(tool).and_then(|argument| arguments.get(argument)) else {
        return;
    };
    let words = number(words);
    let mut known = known();
    let at = known.iter().position(|(number, _)| *number == words);
    let before = at.and_then(|at| known.remove(at));
    let was_password = before.is_some_and(|(_, was_password)| was_password);
    known.push_back((words, is_password || was_password));
    while known.len() > MOST {
        known.pop_front();
    }
}

/// Whether what a call types is a password. `None` while the page did not say so.
pub fn is_password(tool: &str, arguments: &Map<String, Value>) -> Option<bool> {
    let words = number(arguments.get(typing(tool)?)?);
    let known = known();
    let (_, is_one) = known.iter().find(|(number, _)| *number == words)?;
    Some(*is_one)
}

/// Leaves out of a call's arguments what it types, unless that is known to be no password.
pub fn untyped(tool: &str, arguments: &mut Map<String, Value>) {
    let words = typing(tool).and_then(|argument| arguments.get_mut(argument));
    let Some(words) = words else {
        return;
    };
    let number = number(words);
    if !known().contains(&(number, false)) {
        *words = TYPED.into();
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    fn call(words: &str) -> Map<String, Value> {
        let call = json!({"ref": "e1", "text": words});
        call.as_object().cloned().unwrap_or_default()
    }

    fn kept(tool: &str, words: &str) -> Value {
        let mut call = call(words);
        untyped(tool, &mut call);
        assert_eq!(call["ref"], "e1");
        call["text"].take()
    }

    #[test]
    fn typed_words_are_left_out_until_the_page_said_that_they_are_no_password() {
        assert_eq!(kept("browser_act", "a heron"), TYPED);
        assert_eq!(is_password("browser_act", &call("a heron")), None);
        typed("browser_act", &call(" a heron "), false);
        assert_eq!(is_password("browser_act", &call("a heron")), Some(false));
        assert_eq!(is_password("web_read", &call("a heron")), None);
        assert_eq!(kept("browser_act", "a heron"), "a heron");
        typed("browser_act", &call("a heron"), true);
        assert_eq!(kept("browser_act", "a heron"), TYPED);
        typed("browser_act", &call("a heron"), false);
        assert_eq!(kept("browser_act", "a heron"), TYPED, "it stays a password");
        // No other tool types.
        assert!(!types("write_file"));
        assert_eq!(kept("write_file", "a tern"), "a tern");
        typed("write_file", &call("a tern"), false);
        assert_eq!(kept("browser_act", "a tern"), TYPED);
    }
}
