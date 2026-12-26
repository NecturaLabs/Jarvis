//! The guides that come with Jarvis. Jarvis Web has those of its engine instead, as the terminal client does.

use crate::{Guide, Kind, front, text::tools};

macro_rules! guides {
    ($($name:literal)*) => {
        [$(($name, include_str!(concat!("../../../contracts/guides/", $name, ".md")))),*]
    };
}

/// In the order in which the prompt lists them.
const GUIDES: [(&str, &str); 6] = guides!(
    "coding-workspace" "files" "game-lookup" "pc" "rea" "web-research"
);

pub fn names() -> impl Iterator<Item = &'static str> {
    GUIDES.iter().map(|(name, _)| *name)
}

pub fn desktop() -> Vec<Guide> {
    let read = |(name, text): &(&str, &str)| {
        let (description, needs, body) = front::plain(text).expect("a shipped guide has a head");
        Guide {
            name: (*name).to_owned(),
            description,
            body,
            kind: Kind::Shipped,
            requires: tools(&needs),
        }
    };
    GUIDES.iter().map(read).collect()
}
