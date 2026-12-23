//! Which guides the model may ask for by name, for whoever writes the list of its tools.

use std::path::Path;

use jarvis_tools_web::text::inert_chars;
use serde::Deserialize;
use serde_json::Value;

use crate::{
    Guide, Kind,
    facts::FACTS,
    from,
    omarchy::{self, Place},
    own, plugins,
    read::framed,
    shipped,
    text::length,
};

/// Every guide there is on this computer, by name.
#[derive(Clone, Debug, Default, Deserialize)]
pub struct Shelf {
    pub guides: Vec<Named>,
    /// Omarchy's, with their files.
    pub omarchy: Vec<(String, Vec<String>)>,
}

/// A guide without its text.
#[derive(Clone, Debug, Deserialize)]
pub struct Named {
    pub name: String,
    /// The tools it needs.
    pub requires: Vec<String>,
    /// How much room Jarvis's own words around it take in each part.
    pub frame: usize,
}

impl Named {
    fn of(guide: Guide) -> Self {
        let frame = match guide.kind {
            Kind::Shipped | Kind::Own => 0,
            Kind::Plugin => {
                let caveat = FACTS.caveats.get(&guide.name).map(String::as_str);
                let frame = inert_chars(&framed(&guide.name, "", "", false));
                frame + length(caveat.unwrap_or_default()) + 1
            }
        };
        Self {
            name: guide.name,
            requires: guide.requires,
            frame,
        }
    }
}

impl Shelf {
    /// What a desktop has: Jarvis's guides, those in the folder `own`, those of the plugins that
    /// `settings` (`[plugins]`) enables below `plugins`, and Omarchy's. It waits for the disk.
    pub fn of_desktop(own: &Path, plugins: &Path, settings: Value) -> Option<Self> {
        let loaded = plugins::load(&from(settings)?, plugins);
        let guides = crate::desktop(own::read(own).0, &loaded.listed);
        Some(Self {
            guides: guides.into_iter().map(Named::of).collect(),
            omarchy: omarchy::files(&Place::of_system()),
        })
    }

    /// What Jarvis Web has: Jarvis's own guides and no others.
    pub fn of_web() -> Self {
        Self {
            guides: shipped::web().into_iter().map(Named::of).collect(),
            omarchy: Vec::new(),
        }
    }

    /// The guides that `read_skill` may give with these tools, in the order of their names.
    pub fn readable(&self, has: impl Fn(&str) -> bool) -> Vec<&Named> {
        let usable = |guide: &&Named| guide.requires.iter().all(|tool| has(tool));
        let mut guides: Vec<_> = self.guides.iter().filter(usable).collect();
        guides.sort_by(|one, other| one.name.cmp(&other.name));
        guides
    }

    /// The files that `os_skill` may give on a channel, in order.
    pub fn files(&self, by_voice: bool, coding: bool) -> Vec<String> {
        let offered = self.omarchy.iter();
        let offered = offered.filter(|(name, _)| omarchy::is_offered(name, by_voice, coding));
        let named = |(name, files): &(String, Vec<String>)| -> Vec<String> {
            files.iter().map(|file| format!("{name}/{file}")).collect()
        };
        let mut files: Vec<_> = offered.flat_map(named).collect();
        files.sort_unstable();
        files
    }
}

/// The most parts one of `guides` can take when a result has `room`: one of nothing but angle
/// brackets, each four characters once written out, with every part ending in its second half.
pub fn most_parts(guides: &[&Named], room: usize) -> usize {
    let limits = &FACTS.limits;
    let frame = guides.iter().map(|guide| guide.frame).max().unwrap_or(0);
    let room = room.saturating_sub(limits.part.note + limits.part.wrapper + frame);
    let room = room.max(limits.part.least);
    limits.own.bytes.div_ceil((room / 8).max(1))
}

/// The most parts a file of Omarchy's can take when a result has `room`.
pub fn most_file_parts(room: usize) -> usize {
    omarchy::most_parts(room)
}
