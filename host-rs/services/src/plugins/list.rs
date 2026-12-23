//! What `jarvisctl plugins` lists, and what the doctor says of the plugins.

use std::collections::HashMap;

use jarvis_tools_guides::{
    market::{self, MARKETPLACES, folder_of},
    opened::{self, Unread},
    plugins::{self, Loaded},
};
use serde::Serialize;
use serde_json::{Map, Value};

use super::{
    Downloads, KNOWS, Settings,
    git::Git,
    recover_alone, root, say, start_of,
    sync::{apart, markets},
};
use crate::{place::Place, python::text_of, ways::Ways};

/// A marketplace of the settings.
#[derive(Clone, Debug, Serialize)]
pub struct Listed {
    /// How the settings name it.
    pub source: String,
    pub downloaded: bool,
    pub plugins: Vec<ListedPlugin>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    /// Why entries were left out.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub refused: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub commit: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub date: Option<String>,
}

#[derive(Clone, Debug, Serialize)]
pub struct ListedPlugin {
    pub name: String,
    pub description: String,
    pub enabled: bool,
    #[serde(rename = "skills")]
    pub guides: Vec<String>,
    /// What it holds that is never used.
    pub ignored: Vec<String>,
}

/// The guides of the enabled plugins. `None` when the settings are not of this form.
fn loaded(place: &Place, values: &Map<String, Value>) -> Option<Loaded> {
    let root = root(values);
    if Downloads::is_used(values) {
        recover_alone(place, &root);
    }
    let settings: plugins::Settings = serde_json::from_value(values["plugins"].clone()).ok()?;
    Some(plugins::load(&settings, &root))
}

/// The names of the guides that a plugin gives.
pub fn skills_of(place: &Place, values: &Map<String, Value>, plugin: &str) -> Vec<String> {
    let loaded = loaded(place, values);
    loaded
        .as_ref()
        .map_or_else(Vec::new, |loaded| of_plugin(loaded, plugin))
}

fn of_plugin(loaded: &Loaded, plugin: &str) -> Vec<String> {
    let of = |name: &&str| name.split_once(':').is_some_and(|(of, _)| of == plugin);
    loaded.names().filter(of).map(str::to_owned).collect()
}

/// The marketplaces of the settings, with what is downloaded and enabled of them.
pub fn inventory(
    place: &Place,
    values: &Map<String, Value>,
    ways: &mut dyn Ways,
) -> Option<Vec<Listed>> {
    let loaded = loaded(place, values)?;
    Some(listed(values, ways, &loaded))
}

fn listed(values: &Map<String, Value>, ways: &mut dyn Ways, loaded: &Loaded) -> Vec<Listed> {
    let Ok(settings) = Settings::of(values) else {
        return Vec::new();
    };
    let root = root(values);
    let mut git = Git { ways };
    let mut all = Vec::new();
    for spec in &settings.marketplaces {
        let mut row = Listed {
            source: spec.clone(),
            downloaded: false,
            plugins: Vec::new(),
            error: None,
            name: None,
            refused: None,
            commit: None,
            date: None,
        };
        match market::read(&root, spec) {
            Err(Unread::Missing) => {}
            Err(Unread::Because(why)) => row.error = Some(why),
            Ok(market) => {
                let folder = folder_of(spec).unwrap_or_default();
                if let Ok((commit, date)) = git.head(&root.join(MARKETPLACES).join(folder)) {
                    (row.commit, row.date) = (Some(commit), Some(date));
                }
                let plugin = |entry: &market::Entry| ListedPlugin {
                    name: entry.name.clone(),
                    description: entry.description.clone(),
                    enabled: settings
                        .enabled
                        .contains(&format!("{}@{}", entry.name, market.name)),
                    guides: of_plugin(loaded, &entry.name),
                    ignored: market
                        .open(&root, &entry.source)
                        .map(|folder| ignored(&folder))
                        .unwrap_or_default(),
                };
                row.downloaded = true;
                row.plugins = market.entries.iter().map(plugin).collect();
                row.refused = Some(market.refused.clone());
                row.name = Some(market.name);
            }
        }
        all.push(row);
    }
    all
}

/// What a plugin, named as `plugin@marketplace`, holds that is never used.
pub fn ignored_of(values: &Map<String, Value>, plugin: &str) -> Vec<String> {
    let of = || {
        let (name, marketplace) = plugin.split_once('@')?;
        let (settings, root) = (Settings::of(values).ok()?, root(values));
        let markets = settings.marketplaces.iter();
        let mut markets = markets.filter_map(|spec| market::read(&root, spec).ok());
        let market = markets.find(|market| market.name == marketplace)?;
        let entry = market.entries.iter().find(|entry| entry.name == name)?;
        Some(ignored(&market.open(&root, &entry.source).ok()?))
    };
    of().unwrap_or_default()
}

/// What an open folder of a plugin holds that is never used.
fn ignored(folder: &rustix::fd::OwnedFd) -> Vec<String> {
    let held: Vec<_> = opened::names(folder)
        .iter()
        .filter_map(|name| name.text())
        .collect();
    let ignored = KNOWS.ignored.iter();
    ignored
        .filter(|name| held.contains(name))
        .cloned()
        .collect()
}

/// What each repository is called that the settings call for, for its last event in the audit log.
pub fn repositories(values: &Map<String, Value>) -> Vec<String> {
    let Ok(settings) = Settings::of(values) else {
        return Vec::new();
    };
    let root = root(values);
    let mut all = markets(&settings, &root);
    all.extend(apart(&settings, &settings.enabled, &root));
    all.into_iter().map(|wanted| wanted.name).collect()
}

/// The doctor's notes: the commit of each marketplace, updates that failed or wait, and which guides
/// were left out. `last` has the newest event of each repository.
pub fn notes(
    place: &Place,
    values: &Map<String, Value>,
    ways: &mut dyn Ways,
    last: &HashMap<String, Map<String, Value>>,
) -> Vec<String> {
    let Some(loaded) = loaded(place, values).filter(|_| Downloads::is_used(values)) else {
        return Vec::new();
    };
    let mut notes = Vec::new();
    // Python says `None` for what an event lacks.
    let of = |event: &Map<String, Value>, name| text_of(event.get(name).unwrap_or(&Value::Null));
    let last_of = |name: &str, result: &str| {
        let event = last.get(name)?;
        (event.get("result")? == result).then_some(event)
    };
    for row in listed(values, ways, &loaded) {
        if let (Some(name), Some(commit), Some(date)) = (&row.name, &row.commit, &row.date) {
            let day = date.get(..10).unwrap_or(date);
            let about = [
                ("name", &**name),
                ("commit", start_of(commit)),
                ("day", day),
            ];
            notes.push(say("note_commit", &about));
        }
        if let Some(event) = last_of(&row.source, "failed") {
            let why = event
                .get("error")
                .map_or_else(|| "unknown".to_owned(), text_of);
            let at = of(event, "ts");
            let about = [("name", &*row.source), ("at", &at), ("why", &why)];
            notes.push(say("note_failed", &about));
        }
    }
    for name in repositories(values) {
        if let Some(event) = last_of(&name, "held") {
            let (commit, until) = (of(event, "after"), of(event, "until"));
            let about = [
                ("name", &*name),
                ("commit", start_of(&commit)),
                ("until", &until),
            ];
            notes.push(say("note_held", &about));
        }
    }
    let by_itself = values["plugins"]["auto_update"] == true;
    let how = say(
        if by_itself {
            "note_auto"
        } else {
            "note_by_hand"
        },
        &[],
    );
    notes.push(say("note_updates", &[("how", &how)]));
    let count = loaded.names().count();
    if count > 0 {
        let (count, folder) = (count.to_string(), root(values));
        let about = [("count", &*count), ("folder", &folder.to_string_lossy())];
        notes.push(say("note_skills", &about));
    }
    let most = KNOWS.limits.doctor_notes;
    let problems = loaded.notes();
    let shown = problems.iter().take(most);
    notes.extend(shown.map(|why| say("note_problem", &[("why", why)])));
    if problems.len() > most {
        let more = (problems.len() - most).to_string();
        notes.push(say("note_more", &[("count", &more)]));
    }
    notes
}
