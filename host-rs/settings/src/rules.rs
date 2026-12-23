//! The rules that are more than a type and a limit, by their name in the contract.

use std::path::{Component, Path, PathBuf};

use serde_json::{Map, Value};
use toml_edit::TableLike;

use crate::{
    address,
    definition::{DEFINITION, Kind, Numbered, Rule},
    folders::{self, Folders, ends_in},
    voices::CATALOGUE,
    words,
};

type Refused = String;

fn say(name: &str) -> Refused {
    DEFINITION.say(name, &[])
}

fn require(held: bool, name: &str) -> Result<(), Refused> {
    if held { Ok(()) } else { Err(say(name)) }
}

/// Applies one rule to a value and returns what is kept of it. `key` is where it stands.
pub fn of_value(rule: &Rule, value: Value, key: &str, folders: &Folders) -> Result<Value, Refused> {
    match rule {
        Rule::With(numbered) => of_number(*numbered, value, key),
        Rule::Called(name) => match &value {
            Value::String(text) => of_text(name, text, key, folders).map(Value::String),
            _ => unreachable!("{name} is a rule for a text"),
        },
    }
}

fn of_number(rule: Numbered, value: Value, key: &str) -> Result<Value, Refused> {
    match (rule, value) {
        (Numbered::ZeroOrFrom(from), value) => {
            let least = from.to_string();
            match value.as_i64() {
                Some(whole) if whole != 0 && whole < from => {
                    Err(DEFINITION.say("zero_or_from", &[("from", &least)]))
                }
                _ => Ok(value),
            }
        }
        (Numbered::OneLine(most), Value::String(text)) => {
            one_line(&text, most, key).map(Value::String)
        }
        (Numbered::AtMost(most), Value::Array(all)) if all.len() > most => {
            Err(DEFINITION.say("at_most", &[("key", key), ("most", &most.to_string())]))
        }
        (Numbered::EachOneLine(most), Value::Array(all)) => {
            let what = format!("each of {key}");
            let lines = all
                .iter()
                .map(|one| one_line(one.as_str().unwrap_or_default(), most, &what));
            let lines = lines.collect::<Result<Vec<_>, _>>()?;
            let said = lines.into_iter().filter(|line| !line.is_empty());
            Ok(Value::Array(said.map(Value::String).collect()))
        }
        (_, value) => Ok(value),
    }
}

/// A text as one line, with one space between its words.
fn one_line(text: &str, most: usize, what: &str) -> Result<String, Refused> {
    let line = words::collapsed(text);
    let printable = text
        .chars()
        .all(|letter| letter == '\n' || words::is_printable(letter));
    if printable && line.chars().count() <= most {
        return Ok(line);
    }
    let most = most.to_string();
    Err(DEFINITION.say("one_line", &[("key", what), ("most", &most)]))
}

fn of_text(name: &str, text: &str, key: &str, folders: &Folders) -> Result<String, Refused> {
    match name {
        "no_control" => require(!words::has_control(text), name)?,
        "not_empty" if text.is_empty() => return Err(DEFINITION.say(name, &[("key", key)])),
        "not_empty" => {}
        "root" => {
            let rooted = text == "~" || text.starts_with("~/") || text.starts_with('/');
            require(rooted && !words::has_control(text), name)?;
        }
        "deny" => {
            let entry = words::strip(text);
            let entry = folders::pure(entry.strip_prefix("~/").unwrap_or(entry));
            let above = entry.split('/').any(|part| part == "..");
            if entry == "." || entry.starts_with('~') || above {
                return Err(DEFINITION.say(name, &[("entry", &words::quoted(text))]));
            }
        }
        "window" => {
            if let Err(why) = fancy_regex::Regex::new(text) {
                return Err(DEFINITION.say(name, &[("why", &why.to_string())]));
            }
        }
        "whole_path" => {
            let path = words::strip(text);
            let whole = !path.contains('\0')
                && folders::expanded(path, &folders.home).is_some_and(|path| path.is_absolute());
            require(path.is_empty() || whole, name)?;
            return Ok(path.to_owned());
        }
        "plain_words" => {
            let word = words::strip(text);
            let plain = word.chars().all(words::is_printable) && !word.starts_with('-');
            require(plain, name)?;
            return Ok(word.to_owned());
        }
        "local_url" => address::local(text)?,
        "speech_server" => return address::speech_server(text),
        "marketplace" => address::marketplace(text)?,
        _ => unreachable!("the contract has no rule {name}"),
    }
    Ok(text.to_owned())
}

/// What to do instead of the old keys of `[strata]`, when a file has some.
pub fn replaced(table: &dyn TableLike) -> Option<Refused> {
    let mut old: Vec<_> = DEFINITION
        .replaced_by_run_config
        .iter()
        .filter(|key| table.contains_key(key))
        .map(String::as_str)
        .collect();
    old.sort_unstable();
    let keys = old.join(", strata.");
    (!old.is_empty()).then(|| DEFINITION.say("replaced_keys", &[("keys", &keys)]))
}

fn text<'a>(values: &'a Map<String, Value>, key: &str) -> &'a str {
    values.get(key).and_then(Value::as_str).unwrap_or_default()
}

fn number(values: &Map<String, Value>, key: &str) -> f64 {
    values.get(key).and_then(Value::as_f64).unwrap_or(f64::NAN)
}

fn is_on(values: &Map<String, Value>, key: &str) -> bool {
    values.get(key).and_then(Value::as_bool).unwrap_or_default()
}

/// Whether a path is set. `.` is how an empty one is written.
fn is_set(path: &str) -> bool {
    path != "."
}

fn is_file(path: &str, ending: &str) -> bool {
    path.starts_with('/') && ends_in(path, ending)
}

/// Applies one rule that holds between the keys of a section.
pub fn of_section(
    name: &str,
    values: &mut Map<String, Value>,
    folders: &Folders,
) -> Result<(), Refused> {
    let values = &*values;
    match name {
        "ceiling_above_start" => {
            let thinking = DEFINITION.settings.at("agent.thinking");
            let Some(Kind::Choice { of: efforts }) = thinking.map(|key| &key.kind) else {
                unreachable!("the contract has the efforts, least first");
            };
            let rank = |key| efforts.iter().position(|one| one == text(values, key));
            require(rank("thinking_max") >= rank("thinking"), name)
        }
        "check_mode" => mode(values),
        "loose_is_looser" => {
            let looser = number(values, "loose_match") <= number(values, "close_match");
            require(looser, name)
        }
        "check" if values.contains_key("base") => {
            let (model, index) = (text(values, "model"), text(values, "index"));
            require(is_file(model, ".pth"), "rvc_model")?;
            require(!is_set(index) || is_file(index, ".index"), "rvc_index")?;
            require(!text(values, "base").starts_with("rvc:"), "rvc_base")
        }
        "check" if values.contains_key("espeak_voice") => {
            require(is_file(text(values, "file"), ".json"), "bluetts_file")
        }
        "check" => require(is_file(text(values, "file"), ".npz"), "pockettts_file"),
        "check_paths" => {
            let voices = values.get("voices").and_then(Value::as_object);
            if voices.is_none_or(Map::is_empty) {
                return Ok(());
            }
            let (folder, python) = (text(values, "directory"), text(values, "python"));
            require(folder.starts_with('/'), "rvc_directory")?;
            require(!is_set(python) || python.starts_with('/'), "rvc_python")
        }
        "no_stock_collision" => {
            let voices = values.get("voices").and_then(Value::as_object);
            let is_stock = |name: &String| CATALOGUE.bluetts.iter().any(|one| one.id == *name);
            let mut taken: Vec<_> = voices
                .into_iter()
                .flat_map(Map::keys)
                .filter(|voice| is_stock(voice))
                .map(String::as_str)
                .collect();
            taken.sort_unstable();
            if taken.is_empty() {
                return Ok(());
            }
            Err(DEFINITION.say("bluetts_name", &[("names", &taken.join(", "))]))
        }
        "rvc_voice_is_declared" => {
            let voice = text(values, "voice");
            let own = values.get("rvc").and_then(|rvc| rvc.get("voices"));
            match voice.strip_prefix("rvc:") {
                Some(called) if own.and_then(|own| own.get(called)).is_none() => {
                    Err(DEFINITION.say(name, &[("voice", &words::quoted(voice))]))
                }
                _ => Ok(()),
            }
        }
        "wake_words_are_distinct" => {
            let all = values.get("wake_words").and_then(Value::as_array);
            let all = all.map(Vec::as_slice).unwrap_or_default();
            let twice = all
                .iter()
                .enumerate()
                .any(|(place, one)| all[..place].contains(one));
            require(!twice, name)
        }
        "recall_is_off_or_long_enough" => {
            let seconds = number(values, "pc_audio_recall_s");
            require(!(seconds > 0.0 && seconds < 3.0), name)
        }
        "exit_is_not_above_entry" => {
            let below = number(values, "vad_neg_threshold") <= number(values, "vad_threshold");
            require(below, name)
        }
        "point" => {
            let point = values.get("coordinates").and_then(Value::as_array);
            let point: Vec<_> = point.into_iter().flatten().map(Value::as_f64).collect();
            match point.as_slice() {
                [] => Ok(()),
                [latitude, longitude] => {
                    let within =
                        |at: &Option<f64>, most: f64| at.is_some_and(|at| at.abs() <= most);
                    let on_earth = within(latitude, 90.0) && within(longitude, 180.0);
                    require(on_earth, "point_range")
                }
                _ => Err(say("point_length")),
            }
        }
        "workspace_is_not_protected" => workspace(
            text(values, "workspace"),
            &folders.home,
            &folders.protected(),
        ),
        "model_endpoint" => {
            let strata = values.get("strata").and_then(Value::as_object);
            let model = values.get("model").and_then(Value::as_object);
            let elsewhere = strata.is_some_and(|strata| text(strata, "mode") != "local");
            let named = model.is_some_and(|model| !text(model, "base_url").is_empty());
            require(!(elsewhere && named), name)
        }
        _ => unreachable!("the contract has no rule {name}"),
    }
}

/// The address of the model server must fit where it runs.
fn mode(values: &Map<String, Value>) -> Result<(), Refused> {
    let (mode, url) = (text(values, "mode"), text(values, "url"));
    let own_authority = is_set(text(values, "tls_ca"));
    let plain = is_on(values, "allow_plain_http");
    if mode == "remote" {
        address::remote(url, plain)?;
        require(!own_authority || url.starts_with("https://"), "mode_ca")?;
    } else {
        let set = !url.is_empty() || plain || own_authority || is_on(values, "remote_pictures");
        require(!set, "mode_remote")?;
    }
    let listen = text(values, "listen");
    let fits = address::is_private_address(listen) && (mode == "backend" || listen == "127.0.0.1");
    require(fits, "mode_listen")
}

/// Jarvis's own folder may not be home, a hidden folder under it, or where Jarvis or the system
/// keeps something, which is `kept`.
pub fn workspace(folder: &str, home: &Path, kept: &[PathBuf]) -> Result<(), Refused> {
    let named = match folder.strip_prefix('~') {
        Some(rest) => {
            let mut named = home.to_owned().into_os_string();
            named.push(rest);
            PathBuf::from(named)
        }
        None => PathBuf::from(folder),
    };
    let dots = named.components().any(|part| part == Component::ParentDir);
    require(!dots, "workspace_dots")?;
    let (folder, home) = (folders::real(&named), folders::real(home));
    require(!home.starts_with(&folder), "workspace_home")?;
    let hidden = folder.strip_prefix(&home).is_ok_and(|below| {
        below
            .iter()
            .any(|part| part.as_encoded_bytes().starts_with(b"."))
    });
    require(!hidden, "workspace_hidden")?;
    let system = folders::SYSTEM.map(Path::new);
    for shut in kept.iter().map(PathBuf::as_path).chain(system) {
        let shut = folders::real(shut);
        if folder.starts_with(&shut) || shut.starts_with(&folder) {
            let shut = shut.to_string_lossy();
            return Err(DEFINITION.say("workspace_shut", &[("folder", &shut)]));
        }
    }
    Ok(())
}
