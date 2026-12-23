//! The groups of tools, one file for each. A new one goes on the list of [`all`].

mod spotify;
mod stats;

use std::path::Path;

use jarvis_tools_media::Piece;
use jarvis_tools_spotify::Memory;
use jarvis_tools_web::wire::Later;

use jarvis_services::Place;
use serde_json::{Map, Value};

use crate::tool::Group;

/// Every group there is, for one conversation.
pub fn all(values: &Map<String, Value>, place: &Place, session: &str) -> Vec<Box<dyn Group>> {
    vec![
        Box::new(stats::Stats),
        Box::new(spotify::Music::new(values, place, session)),
    ]
}

/// Answers a call that asks nothing back. Whatever it asks all the same is refused.
pub(crate) struct Nobody;

impl jarvis_tools_web::page::Gate for Nobody {
    fn may_open<'a>(&'a self, _: &'a str) -> Later<'a, bool> {
        Box::pin(async { false })
    }
}

impl jarvis_tools_media::Caller for Nobody {
    fn started(&self, _: &str, _: &str) {}
    fn hear<'a>(&'a self, _: Piece<'a>) -> Later<'a, Option<String>> {
        Box::pin(async { None })
    }
    fn show<'a>(&'a self, _: &'a str, _: &'a Path) -> Later<'a, bool> {
        Box::pin(async { false })
    }
}

impl jarvis_tools_spotify::Caller for Nobody {
    fn sounds(&self, _: Vec<String>) -> Later<'_, Vec<Option<String>>> {
        Box::pin(async { Vec::new() })
    }
    fn keep(&self, _: &Memory) -> Later<'_, ()> {
        Box::pin(async {})
    }
    fn may_save(&self) -> Later<'_, bool> {
        Box::pin(async { false })
    }
}
