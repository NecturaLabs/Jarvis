//! What is said to the model around its templates: `contracts/prompt.json`.

use std::{collections::HashMap, sync::LazyLock};

use serde::Deserialize;

type Words = HashMap<String, String>;

pub static SAID: LazyLock<Said> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/prompt.json"))
        .expect("the contracts are JSON of this form")
});

/// The parts of the contract that Rust says.
#[derive(Deserialize)]
pub struct Said {
    /// Who writes in a browser chat.
    pub audience: Words,
    pub abilities: Abilities,
    pub pictures: Words,
    pub hearing: Words,
    pub front_end: Words,
    /// Those that differ between the PC and the web, by the place they fill.
    pub rules: HashMap<String, Words>,
    pub shared_channels: String,
    pub sing: String,
    pub site_check: String,
    pub coding_by_voice: String,
    #[serde(rename = "where")]
    pub places: Words,
    pub workspace: Words,
    pub numbers: Numbers,
    pub model: Words,
    pub profile: Words,
    pub addendum: Words,
    /// What the voice hears of the PC's own sound: nothing. The chat never hears a sound.
    pub pc_audio: String,
    pub toolbox: Words,
    pub persona: Persona,
    pub voice: Voice,
    pub notes: Words,
    /// Of calls that were cut or may not stand beside others.
    pub calls: Words,
    /// What a reply in another language says of an action that did not go through.
    pub status: HashMap<String, Words>,
}

#[derive(Deserialize)]
pub struct Abilities {
    /// Each with the tool it needs.
    pub desktop: Vec<(String, String)>,
    pub always: String,
    pub said: String,
}

#[derive(Deserialize)]
pub struct Numbers {
    pub plain: String,
    pub grouped: String,
    pub marks: Words,
}

#[derive(Deserialize)]
pub struct Persona {
    pub identity: String,
    pub name: String,
    pub traits: String,
    pub address: String,
    pub last: String,
    /// In a browser chat, whose user writes the personality.
    pub described: String,
    pub earlier: String,
    /// The personality as it ships, there and on a PC.
    pub web: String,
    pub desktop: String,
    /// The one trait that names whom it is loyal to.
    pub loyalty: Words,
}

#[derive(Deserialize)]
pub struct Voice {
    pub said: String,
    /// The pronouns, and the forms of a word.
    pub female: (String, String),
    pub male: (String, String),
}

/// Puts each value in its `{place}` of a template, in one pass: braces in a value stay as they are,
/// and a place that no value is for (an example's `{artist}`) is left alone.
pub fn template(template: &str, with: &[(&str, &str)]) -> String {
    let mut said = String::with_capacity(template.len());
    let mut rest = template;
    while let Some((before, after)) = rest.split_once('{') {
        said.push_str(before);
        let place = after.split_once('}');
        let value = place.and_then(|(name, after)| {
            let (_, value) = with.iter().find(|(known, _)| *known == name)?;
            Some((value, after))
        });
        rest = if let Some((value, after)) = value {
            said.push_str(value);
            after
        } else {
            said.push('{');
            after
        };
    }
    said + rest
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_place_is_filled_once_and_an_unknown_one_is_left() {
        let with = [("name", "{words}"), ("words", "30")];
        assert_eq!(
            template("{name}, {words} {artist} {", &with),
            "{words}, 30 {artist} {"
        );
        assert_eq!(template("{{name}} {na{words}", &with), "{{words}} {na30");
    }
}
