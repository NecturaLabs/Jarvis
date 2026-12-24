//! The groups of tools, one file for each. A new one goes on the list of [`all`].

mod apps;
mod browser;
mod calc;
mod desktop;
mod documents;
mod files;
pub(crate) mod guides;
mod links;
mod listed;
mod media;
mod memory;
mod own;
mod schedule;
mod screen;
mod shell;
mod shown;
mod sound;
mod spawned;
mod spotify;
mod stats;
mod web;

use std::sync::Arc;

use jarvis_services::Place;
use serde_json::{Map, Value};

pub use links::{Leaves, Links, OfWeb};

use crate::tool::Group;

/// Every group there is, for one conversation.
pub fn all(values: &Map<String, Value>, place: &Place, session: &str) -> Vec<Box<dyn Group>> {
    let links = Arc::new(Links::new(values, place));
    let listed = Arc::<listed::Listed>::default();
    vec![
        Box::new(own::Own),
        Box::new(calc::Calculator),
        Box::new(schedule::Schedule::new(place)),
        Box::new(memory::Memories::new(place, session)),
        Box::new(guides::Guides::new(values, place, session)),
        Box::new(stats::Stats),
        Box::new(files::Files::new(values, place)),
        Box::new(shell::Commands::new(values, place, session)),
        Box::new(apps::Apps::new(listed)),
        Box::new(screen::Screen::default()),
        Box::new(sound::Sound),
        Box::new(documents::Documents::new(values, place)),
        Box::new(spotify::Music::new(values, place, session)),
        Box::new(web::Web(links.clone())),
        Box::new(media::Videos::new(values, place, links.clone())),
        Box::new(browser::Browsing::new(values, place, links)),
    ]
}

/// Those of one request in Jarvis Web, and the links that they share.
pub fn of_web(
    values: &Map<String, Value>,
    place: &Place,
    web: OfWeb,
) -> (Vec<Box<dyn Group>>, Arc<Links>) {
    let links = Arc::new(Links::of_web(values, place, web));
    let groups: Vec<Box<dyn Group>> = vec![
        Box::new(calc::Calculator),
        Box::new(web::Web(links.clone())),
        Box::new(browser::Browsing::new(values, place, links.clone())),
    ];
    (groups, links)
}

/// Lets the groups of a mode go on with what those of the mode before remember.
pub fn go_on(groups: &mut [Box<dyn Group>], before: &[Box<dyn Group>]) {
    for (group, before) in groups.iter_mut().zip(before) {
        if let Some(memory) = before.memory() {
            group.go_on(memory);
        }
    }
}
