//! `jarvisctl update`. The work itself is in `jarvis_services::update`.
//!
//! The code of the newer Jarvis checks it, writes its units and waits for its services
//! (`finish_update`).

use std::env;

use jarvis_services::{
    lifecycle::Talk as _,
    runner::Runner,
    steps::Steps,
    units::{UPDATE_BY_TIMER, UPDATE_UV},
    update,
};

use crate::{change::Call, door::Answer, lifecycle::audited, line::Asked};

/// Does what was asked for and gives the exit code.
pub fn answer(call: Call, asked: &Asked) -> Answer {
    let quiet = asked.has("--quiet");
    let asked = update::Asked {
        apply: asked.has("--apply"),
        auto: asked.value("--auto").map(|word| word == "on"),
        by_timer: env::var(UPDATE_BY_TIMER).is_ok_and(|by| by == "1"),
        uv: env::var(UPDATE_UV).ok(),
    };
    call.goes(move |call| {
        let place = call.place.clone();
        call.apart(|call| {
            audited(call, |talk, audit| {
                let mut ways = match Runner::new(&place) {
                    Ok(ways) => ways,
                    Err(why) => {
                        talk.warn(&why.to_string());
                        return 1;
                    }
                };
                let mut steps = Steps {
                    place: &place,
                    ways: &mut ways,
                    talk,
                    audit,
                    quiet,
                };
                update::run(&mut steps, &asked)
            })
        })
    })
}
