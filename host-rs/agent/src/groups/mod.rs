//! The groups of tools, one file for each. A new one goes on the list of [`all`].

mod desktop;
mod files;
mod own;
mod shell;
mod spotify;
mod stats;

use jarvis_services::Place;
use serde_json::{Map, Value};

use crate::tool::Group;

/// Every group there is, for one conversation.
pub fn all(values: &Map<String, Value>, place: &Place, session: &str) -> Vec<Box<dyn Group>> {
    vec![
        Box::new(own::Own),
        Box::new(stats::Stats),
        Box::new(files::Files::new(values, place)),
        Box::new(shell::Commands::new(values, place, session)),
        Box::new(spotify::Music::new(values, place, session)),
    ]
}
