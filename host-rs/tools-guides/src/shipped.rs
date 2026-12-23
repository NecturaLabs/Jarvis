//! The guides that come with Jarvis. The web has some that a desktop does not, and some in other words.

use crate::{Guide, Kind, facts::FACTS, front, text::tools};

macro_rules! guides {
    ($($name:literal)*) => {
        [$(($name, include_str!(concat!("../../../contracts/guides/", $name, ".md")))),*]
    };
}

/// In the order in which the prompt lists them.
const GUIDES: [(&str, &str); 9] = guides!(
    "coding-workspace" "files" "frontend-design" "game-lookup" "pc" "rea" "rendered-ui"
    "security-guidance" "web-research"
);
/// How to work in the web's own workspace, in place of the guide to a project on the PC.
const WORKSPACE: &str = include_str!("../../../contracts/guides/workspace-web.md");

pub fn names() -> impl Iterator<Item = &'static str> {
    GUIDES.iter().map(|(name, _)| *name)
}

/// What the web reads: Jarvis's own guides, all of them and no others.
pub fn web() -> Vec<Guide> {
    let mut guides = all();
    for guide in &mut guides {
        guide.body = match &*guide.name {
            "coding-workspace" => WORKSPACE.to_owned(),
            "web-research" => FACTS.web.research.clone(),
            _ => guide
                .body
                .replace("the owner", "the user")
                .replace("The owner", "The user"),
        };
    }
    guides
}

pub fn desktop() -> Vec<Guide> {
    let mut guides = all();
    guides.retain(|guide| !FACTS.shipped.web_only.contains(&guide.name));
    guides
}

fn all() -> Vec<Guide> {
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
