//! Brings a file of an older release up to the schema version this one reads.
//!
//! The steps are those of `jarvis/config_migrate.py`. A new one goes into both while both exist.

use serde_json::Value;
use toml_edit::{DocumentMut, Item, TableLike, value};

use crate::{definition::DEFINITION, words::quoted};

/// The sentence for a file of a newer Jarvis, which the terminal client says, too.
const TEXTS: &str = include_str!("../../../contracts/texts.json");

/// What bringing a file up to date did.
#[derive(Debug, Default)]
pub struct Migration {
    /// The schema version of the file.
    pub found: i64,
    /// What changed, a sentence each.
    pub notes: Vec<String>,
    /// The notes on settings that nothing reads any more. Every command says them.
    pub retired: Vec<String>,
    /// The keys that changed: those taken out, and those that got a value.
    pub(crate) changes: Vec<(Vec<String>, Option<Value>)>,
}

/// A file on its way, and what was done to it.
struct Steps<'a> {
    file: &'a mut DocumentMut,
    done: Migration,
}

/// The schema version this release reads and writes.
pub fn newest() -> i64 {
    let key = DEFINITION.settings.at("schema_version");
    key.and_then(|key| key.default.as_ref())
        .and_then(Value::as_i64)
        .expect("the contract says the schema version")
}

fn version_of(file: &DocumentMut) -> Result<i64, String> {
    let Some(item) = file.get("schema_version") else {
        return Ok(newest()); // written by hand: as this release reads it
    };
    match item.as_integer() {
        Some(version) if version > newest() => {
            let texts: Value = serde_json::from_str(TEXTS).expect("the contracts are JSON");
            let newer = texts["settings"]["newer"].as_str().unwrap_or_default();
            Err(newer
                .replace("{version}", &version.to_string())
                .replace("{newest}", &newest().to_string()))
        }
        Some(version) if version > 0 => Ok(version),
        _ => {
            let shown = item.as_str().map_or_else(|| plain(item), quoted);
            Err(DEFINITION.say("schema_version", &[("version", &shown)]))
        }
    }
}

/// A value that is no text, as Python shows it.
fn plain(item: &Item) -> String {
    match item.as_bool() {
        Some(true) => "True".into(),
        Some(false) => "False".into(),
        None => item.to_string().trim().to_owned(),
    }
}

/// Changes `file` in place.
pub fn migrate(file: &mut DocumentMut) -> Result<Migration, String> {
    let found = version_of(file)?;
    let done = Migration {
        found,
        ..Migration::default()
    };
    let mut steps = Steps { file, done };
    if found < 2 {
        steps.keep_consent_bypass();
    }
    if found < 3 {
        steps.drop_asking();
    }
    if found < 4 {
        steps.acknowledge();
    }
    if found < newest() {
        steps.file["schema_version"] = value(newest());
        let way = vec!["schema_version".into()];
        steps.done.changes.push((way, Some(newest().into())));
    }
    for (section, keys) in &DEFINITION.retired.0 {
        for key in keys {
            if steps.remove(section, key).is_some() {
                let note = DEFINITION.say("retired", &[("key", &format!("{section}.{key}"))]);
                steps.done.retired.push(note);
            }
        }
    }
    steps.done.notes.extend_from_slice(&steps.done.retired);
    Ok(steps.done)
}

impl Steps<'_> {
    fn note(&mut self, name: &str, filled: &[(&str, &str)]) {
        self.done.notes.push(DEFINITION.say(name, filled));
    }

    fn section(&mut self, name: &str) -> Option<&mut dyn TableLike> {
        self.file.get_mut(name)?.as_table_like_mut()
    }

    fn remove(&mut self, name: &str, key: &str) -> Option<Item> {
        let gone = self.section(name)?.remove(key)?;
        let way = vec![name.to_owned(), key.to_owned()];
        self.done.changes.push((way, None));
        Some(gone)
    }

    /// From 1 to 2: a file without the key relied on its old default. The next step takes the key
    /// out again, so it never comes into a file.
    fn keep_consent_bypass(&mut self) {
        let boundaries = self.file.entry("boundaries");
        let boundaries = boundaries.or_insert_with(toml_edit::table);
        if let Some(table) = boundaries.as_table_like_mut()
            && !table.contains_key("bypass_consent")
        {
            table.insert("bypass_consent", value(true));
            self.note("consent_kept", &[]);
        }
    }

    /// From 2 to 3: nothing asks before acting any more (ADR 0041).
    fn drop_asking(&mut self) {
        const KEYS: [(&str, &str); 6] = [
            ("boundaries", "bypass_consent"),
            ("boundaries", "bypass_floor"),
            ("audio", "confirm_window_s"),
            ("audio", "confirm_key_s"),
            ("audio", "pc_audio_grant_s"),
            ("audio", "confirm_blocks_on_pc_speech"),
        ];
        for (section, key) in KEYS {
            if self.remove(section, key).is_some() {
                self.note("asking_dropped", &[("key", &format!("{section}.{key}"))]);
            }
        }
        let boundaries = self.section("boundaries");
        let classes = boundaries.and_then(|table| table.get_mut("classes"));
        let Some(classes) = classes.and_then(Item::as_table_like_mut) else {
            return;
        };
        let asking = |item: &Item| matches!(item.as_str(), Some("confirm" | "strong"));
        let dropped: Vec<_> = classes
            .iter()
            .filter(|(_, class)| asking(class))
            .map(|(name, class)| {
                (
                    name.to_owned(),
                    class.as_str().unwrap_or_default().to_owned(),
                )
            })
            .collect();
        for (name, _) in &dropped {
            classes.remove(name);
        }
        for (name, class) in dropped {
            self.note("class_dropped", &[("name", &name), ("class", &class)]);
            let way = vec!["boundaries".into(), "classes".into(), name];
            self.done.changes.push((way, None));
        }
    }

    /// From 3 to 4: `audio.acknowledge` replaces `audio.heard_cue`.
    fn acknowledge(&mut self) {
        let Some(heard) = self.remove("audio", "heard_cue") else {
            return;
        };
        let audio = self.section("audio").expect("the key was in it");
        if heard.as_bool() == Some(false) && !audio.contains_key("acknowledge") {
            audio.insert("acknowledge", value("off"));
            let way = vec!["audio".into(), "acknowledge".into()];
            self.done.changes.push((way, Some("off".into())));
            self.note("cue_off", &[]);
        } else {
            self.note("cue_dropped", &[]);
        }
    }
}
