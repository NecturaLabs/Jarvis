//! The guides of the plugins the user enabled. Nothing else of a plugin is read, and none of it is run
//! (docs/adr/0027).

use std::{
    collections::{BTreeSet, HashMap},
    path::Path,
};

use serde::{Deserialize, Serialize};

use crate::{
    Guide, Kind,
    facts::{FACTS, say},
    front, market,
    market::Market,
    opened::{self, Unread, descend},
    read::framed,
    text::{cut_at_word, is_control, is_name, length, strip, tidy, tools},
};

/// `[plugins]` of the settings, as far as it matters here.
#[derive(Deserialize)]
pub struct Settings {
    marketplaces: Vec<String>,
    /// `plugin@marketplace`.
    enabled: Vec<String>,
    always_on: AlwaysOn,
    always_on_args: HashMap<String, String>,
    hide: Vec<String>,
}

/// The guides whose whole text is in a channel's prompt. `coding` is any channel in coding mode.
#[derive(Deserialize)]
struct AlwaysOn {
    chat: Vec<String>,
    voice: Vec<String>,
    coding: Vec<String>,
}

/// What the plugins give: the guides to list, why any was left out, and what is always on.
#[derive(Default, Serialize)]
pub struct Loaded {
    #[serde(rename = "guides")]
    pub(crate) listed: Vec<Guide>,
    notes: Vec<String>,
    /// Each guide that is always on, with its text for the prompt.
    sections: Vec<(String, String)>,
    active: Vec<(&'static str, Vec<String>)>,
}

impl Loaded {
    /// The names of the guides that are listed, each `plugin:guide`.
    pub fn names(&self) -> impl Iterator<Item = &str> {
        self.listed.iter().map(|guide| &*guide.name)
    }

    /// The guides whose whole text is in the prompt `slot` (`voice`, `chat` or `coding`).
    pub(crate) fn always_on(&self, slot: &str) -> &[String] {
        let on = self.active.iter().find(|(known, _)| *known == slot);
        on.map_or(&[], |(_, names)| names)
    }

    /// That text, each guide after an empty line.
    pub(crate) fn text(&self, slot: &str) -> String {
        let text = |name: &String| {
            let section = self.sections.iter().find(|(known, _)| known == name);
            section.map(|(_, text)| format!("\n{text}"))
        };
        self.always_on(slot).iter().filter_map(text).collect()
    }

    /// Why any was left out.
    pub fn notes(&self) -> &[String] {
        &self.notes
    }
}

/// Reads the guides of every enabled plugin that was downloaded below `root`.
pub fn load(settings: &Settings, root: &Path) -> Loaded {
    let mut notes = Vec::new();
    // Each with the marketplace it came from.
    let mut gathered: Vec<(&str, Guide)> = Vec::new();
    if !settings.enabled.is_empty() {
        let markets = markets(settings, root, &mut notes);
        for enabled in &settings.enabled {
            let (name, marketplace) = enabled.split_once('@').unwrap_or((enabled, ""));
            let Some(market) = markets.iter().find(|market| market.name == marketplace) else {
                notes.push(format!("{enabled}: {}", say("plugins", "not_added", &[])));
                continue;
            };
            let Some(entry) = market.entries.iter().find(|entry| entry.name == name) else {
                let with = [("marketplace", marketplace), ("name", name)];
                notes.push(format!(
                    "{enabled}: {}",
                    say("plugins", "not_listed", &with)
                ));
                continue;
            };
            let because = |why| format!("{name}: {why}");
            let folder = market.open(root, &entry.source);
            match folder {
                Err(Unread::Missing) => notes.push(because(say("plugins", "missing", &[]))),
                Err(Unread::Because(why)) => notes.push(because(why)),
                Ok(folder) => {
                    let guides = guides_of(&folder, name, &mut notes);
                    gathered.extend(guides.into_iter().map(|guide| (marketplace, guide)));
                }
            }
        }
    }
    let guides = unshared(gathered, &mut notes);
    let guides = within_limits(settings, guides, &mut notes);
    arranged(settings, guides, notes)
}

/// The marketplaces that were downloaded. The first one keeps a name that two have.
fn markets(settings: &Settings, root: &Path, notes: &mut Vec<String>) -> Vec<Market> {
    let mut markets: Vec<Market> = Vec::new();
    for spec in &settings.marketplaces {
        let market = match market::read(root, spec) {
            Ok(market) => market,
            Err(Unread::Missing) => {
                notes.push(say("plugins", "marketplace_missing", &[("spec", spec)]));
                continue;
            }
            Err(Unread::Because(why)) => {
                notes.push(format!("marketplace {spec}: {why}"));
                continue;
            }
        };
        let name = &market.name;
        let is_taken = markets.iter().any(|other| other.name == *name);
        if is_taken {
            let with = [("spec", spec.as_str()), ("name", name)];
            notes.push(say("plugins", "marketplace_taken", &with));
        }
        notes.extend(market.refused.iter().map(|why| {
            let with = [("name", name.as_str()), ("why", why)];
            say("plugins", "marketplace_left_out", &with)
        }));
        if !is_taken {
            markets.push(market);
        }
    }
    markets
}

/// The guides in a plugin's open folder.
fn guides_of(plugin: &rustix::fd::OwnedFd, name: &str, notes: &mut Vec<String>) -> Vec<Guide> {
    let limit = FACTS.limits.plugins.of_one;
    let folder = match descend(plugin, &["skills"]) {
        Ok(folder) => folder,
        Err(why) => {
            let why = match why {
                Unread::Missing => say("plugins", "no_folder", &[]),
                Unread::Because(why) => why,
            };
            notes.push(format!("{name}: {why}"));
            return Vec::new();
        }
    };
    // A file beside the guides, such as a README, is none and needs no word.
    let (names, has_more) = opened::first_names(&folder, limit);
    let mut guides = Vec::new();
    for guide in names {
        match guide_in(&folder, guide.text().unwrap_or_default(), name) {
            Ok(guide) => guides.push(guide),
            Err(why) => notes.push(format!("{name}:{}: {why}", guide.tidy(40).shown())),
        }
    }
    if has_more {
        let why = say("plugins", "of_one", &[("limit", &limit.to_string())]);
        notes.push(format!("{name}: {why}"));
    }
    guides
}

fn guide_in(folder: &rustix::fd::OwnedFd, name: String, plugin: &str) -> Result<Guide, String> {
    let limits = &FACTS.limits.plugins;
    let because = |what| say("plugins", what, &[]);
    if !is_name(&name) {
        return Err(because("skill_name"));
    }
    let shared = because("shared");
    let text = descend(folder, &[&name])
        .and_then(|folder| opened::read(&folder, &FACTS.omarchy.file, limits.bytes, &shared))
        .map_err(|why| match why {
            Unread::Missing => because("no_file"),
            Unread::Because(why) => why,
        })?;
    let (keys, body) = front::plugin(&text).ok_or_else(|| because("front"))?;
    let key = |key| keys.get(key).map(String::as_str).unwrap_or_default();
    let description = strip(key("description"));
    if description.is_empty() {
        return Err(because("front"));
    }
    let body: String = body.chars().filter(|letter| !is_control(*letter)).collect();
    let body = strip(&body);
    if body.is_empty() {
        return Err(because("no_body"));
    }
    Ok(Guide {
        name: format!("{plugin}:{name}"),
        description: cut_at_word(
            tidy(description, limits.description_read),
            limits.description,
        ),
        body: format!("{body}\n"),
        kind: Kind::Plugin,
        requires: tools(key("requires")),
    })
}

/// The guides whose name the plugins of one marketplace have alone. The settings name a guide without its
/// marketplace, so another's would take the approval that was given to the first.
fn unshared(gathered: Vec<(&str, Guide)>, notes: &mut Vec<String>) -> Vec<Guide> {
    let mut sources: Vec<(String, BTreeSet<&str>)> = Vec::new();
    for (marketplace, guide) in &gathered {
        match sources.iter_mut().find(|(name, _)| *name == guide.name) {
            Some((_, from)) => {
                from.insert(marketplace);
            }
            None => sources.push((guide.name.clone(), BTreeSet::from([*marketplace]))),
        }
    }
    sources.retain(|(_, from)| from.len() > 1);
    for (name, from) in &sources {
        let from = from.iter().copied().collect::<Vec<_>>().join(" and ");
        let with = [("name", name.as_str()), ("marketplaces", &from)];
        notes.push(say("plugins", "shared_name", &with));
    }
    let guides = gathered.into_iter().map(|(_, guide)| guide);
    guides
        .filter(|guide| !sources.iter().any(|(name, _)| *name == guide.name))
        .collect()
}

fn within_limits(settings: &Settings, guides: Vec<Guide>, notes: &mut Vec<String>) -> Vec<Guide> {
    let limits = &FACTS.limits.plugins;
    let mut kept = Vec::new();
    let mut room = limits.descriptions;
    for guide in guides {
        if kept.len() >= limits.count {
            let limit = limits.count.to_string();
            notes.push(say("plugins", "count", &[("limit", &limit)]));
            break;
        }
        // One that is not listed takes no room in the list.
        if !settings.hide.contains(&guide.name) {
            let size = length(&guide.description);
            if size > room {
                let limit = limits.descriptions.to_string();
                let why = say("plugins", "descriptions", &[("limit", &limit)]);
                notes.push(format!("{}: {why}", guide.name));
                continue;
            }
            room -= size;
        }
        kept.push(guide);
    }
    kept
}

/// Decides what is always on in each channel, and what is listed.
fn arranged(settings: &Settings, mut guides: Vec<Guide>, mut notes: Vec<String>) -> Loaded {
    let limits = &FACTS.limits.plugins;
    // The last one of a name counts, as when a plugin is enabled twice.
    let named = |name: &str| guides.iter().rfind(|guide| guide.name == name);
    for name in settings.hide.iter().filter(|name| named(name).is_none()) {
        notes.push(say("plugins", "hide", &[("name", name)]));
    }
    let mut sections: Vec<(String, String)> = Vec::new();
    let mut active = Vec::new();
    let AlwaysOn {
        chat,
        voice,
        coding,
    } = &settings.always_on;
    for (channel, names) in [("chat", chat), ("voice", voice), ("coding", coding)] {
        let mut total = 0;
        let mut on = Vec::new();
        for name in names {
            let because = |what, size: usize, limit: usize| {
                let with = [
                    ("channel", channel),
                    ("name", name.as_str()),
                    ("size", &size.to_string()),
                    ("limit", &limit.to_string()),
                ];
                say("plugins", what, &with)
            };
            let Some(guide) = named(name) else {
                notes.push(because("always_on", 0, 0));
                continue;
            };
            let size = guide.body.len();
            if size > limits.always_on_bytes {
                notes.push(because("too_long", size, limits.always_on_bytes));
            } else if total + size > limits.always_on_total_bytes {
                notes.push(because("too_much", size, limits.always_on_total_bytes));
            } else {
                total += size;
                on.push(name.clone());
                if !sections.iter().any(|(shown, _)| shown == name) {
                    let argument = settings.always_on_args.get(name);
                    let argument = argument.map(String::as_str).unwrap_or_default();
                    let text = framed(&guide.name, &guide.body, argument, true);
                    sections.push((name.clone(), text));
                }
            }
        }
        active.push((channel, on));
    }
    guides.retain(|guide| !settings.hide.contains(&guide.name));
    Loaded {
        listed: guides,
        notes,
        sections,
        active,
    }
}
