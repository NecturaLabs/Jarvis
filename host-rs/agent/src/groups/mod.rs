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
mod profile;
mod schedule;
mod screen;
pub(crate) mod service;
mod shell;
mod shown;
mod sound;
mod spawned;
mod spotify;
mod stats;
mod web;

use std::{path::Path, sync::Arc};

use jarvis_services::Place;
use jarvis_speech::Client;
pub use media::{Downloads, Tells};
use serde_json::{Map, Value};
pub use spotify::Warm;

pub use links::{Leaves, Links, OfWeb};
pub use media::Relay;
pub use shown::folder as pictures;

use crate::tool::Group;

/// The way to the speech service, with these settings.
pub(crate) fn speech(values: &Map<String, Value>, place: &Place) -> Arc<Client> {
    let models = values["data_dir"].as_str().unwrap_or_default();
    let socket = links::runtime(place).join("speech.sock");
    Client::new(socket, "tool", Path::new(models), &values["audio"])
}

/// Every group there is, for one conversation.
pub fn all(values: &Map<String, Value>, place: &Place, session: &str) -> Vec<Box<dyn Group>> {
    let links = Arc::new(Links::new(values, place));
    let listed = Arc::<listed::Listed>::default();
    let speech = speech(values, place);
    vec![
        Box::new(own::Own),
        Box::new(profile::Profile),
        Box::new(calc::Calculator),
        Box::new(schedule::Schedule::new(place)),
        Box::new(memory::Memories::new(place)),
        Box::new(guides::Guides::new(values, place)),
        Box::new(stats::Stats),
        Box::new(files::Files::new(values, place)),
        Box::new(shell::Commands::new(values, place, session)),
        Box::new(apps::Apps::new(listed)),
        Box::new(screen::Screen::default()),
        Box::new(sound::Sound),
        Box::new(documents::Documents::new(values, place)),
        Box::new(spotify::Music::new(values, place, speech.clone())),
        Box::new(web::Web(links.clone())),
        Box::new(media::Videos::new(values, place, links.clone(), speech)),
        Box::new(browser::Browsing::new(values, place, links)),
    ]
}

/// Those of one request in Jarvis Web, and the links that they share. `session` is the chat it is of. The
/// tools that change files or sites there, and the engine's own, are none of these.
pub fn of_web(
    values: &Map<String, Value>,
    place: &Place,
    web: OfWeb,
    relay: Relay,
) -> (Vec<Box<dyn Group>>, Arc<Links>) {
    let links = Arc::new(Links::of_web(values, place, web));
    let speech = speech(values, place);
    let groups: Vec<Box<dyn Group>> = vec![
        Box::new(own::Own),
        Box::new(calc::Calculator),
        Box::new(memory::Memories::of_web(place)),
        Box::new(guides::Guides::of_web()),
        Box::new(documents::Documents::new(values, place)),
        Box::new(spotify::Music::new(values, place, speech.clone())),
        Box::new(web::Web(links.clone())),
        Box::new(media::Videos::of_web(
            values,
            place,
            links.clone(),
            speech,
            relay,
        )),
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

/// The same for the voice service, with the tools that only it can do. `tells` hears of a download that
/// goes on after its request.
pub fn of_the_service(
    asks: service::Asks,
    tells: Tells,
    values: &Map<String, Value>,
    place: &Place,
    session: &str,
) -> Vec<Box<dyn Group>> {
    // Before the others, of which one says that no voice service runs.
    let mut all: Vec<Box<dyn Group>> = vec![
        Box::new(service::Service(asks)),
        Box::new(Downloads {
            tells,
            sockets: links::runtime(place),
        }),
    ];
    all.extend(self::all(values, place, session));
    all
}
