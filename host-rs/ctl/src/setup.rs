//! `jarvisctl setup` and `uninstall`. The work itself is in `jarvis_services`.

use std::io::{self, BufRead as _, IsTerminal as _, Write as _};

use jarvis_services::{
    setup::{self, Setup, here, resolved},
    terminal::{NoKey, given_key},
    uninstall::{self, Uninstall},
};
use serde_json::{Map, Value};

use crate::{change::Call, door::Answer, line::Asked};

/// Sets Jarvis up.
pub fn answer(call: Call, asked: &Asked) -> Answer {
    let asked = options(asked);
    let place = call.place.clone();
    // Only a person types a key. An agent gives it on the standard input.
    let mut key = match call.agent && io::stdin().is_terminal() {
        true => || Err(NoKey::Shown),
        false => given_key,
    };
    call.goes(move |call| {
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
    })
}

/// The options that were given, as the library names them.
fn options(asked: &Asked) -> setup::Asked {
    let mut given = Map::new();
    for argument in asked.arguments() {
        let Some(option) = argument.options.first() else {
            continue;
        };
        if !asked.has(option) {
            continue;
        }
        let value: Value = match (argument.takes, asked.value(option)) {
            (None, _) => true.into(),
            (Some(_), _) if argument.is_number() => asked.number(option).into(),
            (Some(_), value) => value.into(),
        };
        let name = option.trim_start_matches('-').replace('-', "_");
        given.insert(name, value);
    }
    // Each name is one of the library's: a test sets them all.
    serde_json::from_value(given.into()).unwrap_or_default()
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
