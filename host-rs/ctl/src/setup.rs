//! `jarvisctl setup` and `uninstall`. The work itself is in `jarvis_services`.
//!
//! Python gets a setup whose values it has other words for, before anything is written. Once one of
//! them began, nothing is left to Python.

use std::io::{self, BufRead as _, IsTerminal as _, Write as _};

use jarvis_services::{
    setup::{self, Setup, here, resolved},
    terminal::{NoKey, given_key},
    uninstall::{self, Uninstall},
};
use serde_json::{Map, Value};

use crate::{
    change::Call,
    door::Answer,
    line::{Asked, LINE, Takes},
};

/// Sets Jarvis up. `None` for Python.
pub fn answer(mut call: Call, asked: &Asked) -> Option<Answer> {
    let asked = options(asked)?;
    let place = call.place.clone();
    // Only a person types a key. An agent gives it on the standard input.
    let mut key = match call.agent && io::stdin().is_terminal() {
        true => || Err(NoKey::Shown),
        false => given_key,
    };
    let is_right = Setup {
        place: &place,
        talk: &mut call,
        here: here(),
        key: &mut key,
        resolve: &resolved,
    }
    .is_right(&asked);
    if !is_right {
        return None;
    }
    Some(call.goes(move |call| {
        call.apart(|call| {
            let mut setup = Setup {
                place: &place,
                talk: call,
                here: here(),
                key: &mut key,
                resolve: &resolved,
            };
            as_code(setup.run(&asked))
        })
    }))
}

/// The options that were given, as the library names them.
fn options(asked: &Asked) -> Option<setup::Asked> {
    let command = LINE.command(asked.command)?;
    let mut given = Map::new();
    for argument in &command.arguments {
        let option = argument.options.first()?;
        if !asked.has(option) {
            continue;
        }
        let value: Value = match (argument.takes, asked.value(option)) {
            (None, None) => true.into(),
            // Python reads more kinds of whole numbers, and says what is wrong with others.
            (Some(Takes::One), Some(value)) if argument.is_number() => {
                let is_plain = value.bytes().all(|byte| byte.is_ascii_digit());
                value.parse::<i64>().ok().filter(|_| is_plain)?.into()
            }
            (Some(Takes::One), Some(value)) => value.into(),
            _ => return None,
        };
        let name = option.trim_start_matches('-').replace('-', "_");
        given.insert(name, value);
    }
    serde_json::from_value(given.into()).ok()
}

/// Stops Jarvis and removes what its installer made, once the user agreed.
pub fn uninstall(call: Call, asked: &Asked) -> Answer {
    let asked = uninstall::Asked {
        yes: asked.has("--yes"),
        remove_config: asked.has("--remove-config"),
        remove_data: asked.has("--remove-data"),
        remove_models: asked.has("--remove-models"),
    };
    call.goes(move |call| {
        let place = call.place.clone();
        let is_asked = !call.agent && io::stdin().is_terminal();
        let (code, fields) = call.apart(|call| {
            let mut asks = answered;
            let mut uninstall = Uninstall {
                place: &place,
                talk: call,
                ask: is_asked.then_some(&mut asks),
            };
            uninstall.run(asked)
        });
        if let Some(Value::Object(fields)) = fields {
            call.fields = fields;
        }
        as_code(code)
    })
}

/// What the user types at a question. Nothing for one that could not be shown.
fn answered(question: &str) -> String {
    let mut out = io::stdout();
    let mut typed = Vec::new();
    let shown = out
        .write_all(question.as_bytes())
        .and_then(|()| out.flush());
    let read = shown.and_then(|()| io::stdin().lock().read_until(b'\n', &mut typed));
    match read {
        Ok(_) => String::from_utf8_lossy(&typed).into_owned(),
        Err(_) => String::new(),
    }
}

fn as_code(code: i32) -> u8 {
    u8::try_from(code).unwrap_or(1)
}
