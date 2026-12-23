//! What Jarvis can do: each tool as the model gets it, who is offered it, and the check of a call.
//!
//! The tools are in `contracts/operations/`, which Python reads too (`jarvis/operationdata.py` and
//! `jarvis/offers.py`). This library runs none of them. Whoever does tells it the settings and what
//! is there on the computer ([`Ask`]), and gets the tools in the order in which the model has them.

mod check;
mod contract;
mod given;
mod groups;
mod offer;
mod operation;
pub mod pc;
mod reading;
pub mod web;

pub use contract::{INDEX, always_offered, names};
pub use given::part;
pub use groups::{Group, core, groups};
pub use offer::{
    Ask, Channel, Front, Limits, There, VIEWS, Voice, of_music, of_web, offered, unknown_classes,
};
pub use operation::Operation;

#[cfg(test)]
fn cases() -> serde_json::Value {
    let text = include_str!("../../../contracts/cases/operations.json");
    serde_json::from_str(text).expect("the cases")
}
