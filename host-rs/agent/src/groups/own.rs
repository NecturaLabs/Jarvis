//! What the model may do with the request itself (`_stay_quiet`, `think_operation` and
//! `switch_operation` of `jarvis_host/app.py`). What becomes of an effort or a mode is `calls.rs`'s.

use crate::{
    calls::{SWITCHES, THINKS, said},
    tool::{Asked, Done, Failed, GATE, Group, How},
};

const QUIET: &str = "stay_quiet";

pub struct Own;

impl Group for Own {
    fn has(&self, tool: &str) -> bool {
        [QUIET, THINKS, SWITCHES].contains(&tool)
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let arg = |name: &str| {
            asked
                .args
                .get(name)
                .and_then(|it| it.as_str())
                .unwrap_or_default()
        };
        Ok(match &*asked.tool.name {
            THINKS => Done {
                effort: arg("effort").into(),
                ..Done::of("Thinking harder.")
            },
            SWITCHES => Done {
                mode: arg("mode").into(),
                ..Done::of(format!("Switching to {} mode.", arg("mode")))
            },
            _ => quiet(asked)?,
        })
    }
}

/// Ends the request in silence. A page that asks for silence would hide the answer that the user waits
/// for. What an earlier request read does not count, nor does a text once the request did something.
fn quiet(asked: &Asked<'_>) -> Result<Done, Failed> {
    let remembered = GATE["origins"]["remembered"].as_array();
    let is_new =
        |origin: &String| remembered.is_none_or(|known| !known.iter().any(|one| one == origin));
    if !asked.moment.has_acted && asked.moment.request.outside.iter().any(is_new) {
        return Err(Failed::new(How::Failed, said("quiet_outside")));
    }
    Ok(Done {
        is_quiet: true,
        ..Done::of(said("quiet"))
    })
}
