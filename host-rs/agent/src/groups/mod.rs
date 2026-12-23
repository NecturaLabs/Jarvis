//! The groups of tools, one file for each. A new one goes on the list of [`all`].

mod browser;
mod desktop;
mod files;
mod links;
mod media;
mod own;
mod shell;
mod shown;
mod spotify;
mod stats;
mod web;

use std::sync::Arc;

use jarvis_services::Place;
use serde_json::{Map, Value};

use crate::tool::Group;

/// Every group there is, for one conversation.
pub fn all(values: &Map<String, Value>, place: &Place, session: &str) -> Vec<Box<dyn Group>> {
    let links = Arc::new(links::Links::new(values, place));
    vec![
        Box::new(own::Own),
        Box::new(stats::Stats),
        Box::new(files::Files::new(values, place)),
        Box::new(shell::Commands::new(values, place, session)),
        Box::new(spotify::Music::new(values, place, session)),
        Box::new(web::Web(links.clone())),
        Box::new(media::Videos::new(values, place, links.clone())),
        Box::new(browser::Browsing::new(values, place, links)),
    ]
}

/// Lets the groups of a mode go on with what those of the mode before remember.
pub fn go_on(groups: &mut [Box<dyn Group>], before: &[Box<dyn Group>]) {
    for (group, before) in groups.iter_mut().zip(before) {
        if let Some(memory) = before.memory() {
            group.go_on(memory);
        }
    }
}
