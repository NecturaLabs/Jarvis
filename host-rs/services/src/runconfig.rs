//! Strata's own run config of a model, `strata-<model>.json`, which `strata launch` writes.
//!
//! All that is about one model comes from it: the engine, its options, the tokenizer and the
//! picture reader. Jarvis only sets its own limits on top (`profile.rs`).

use std::{collections::BTreeSet, fs, path::Path, sync::LazyLock};

use jarvis_settings::{
    folders::pure,
    words::{collapsed, is_printable},
};
use regex::Regex;
use serde_json::{Map, Value};

use crate::{
    Refused,
    contract::{CONTRACT, refused},
    engine::{current_paths, split_scale},
    python::{holds, text_of, trouble},
    strata::{Role, Strata, set},
};

/// The tag of a quantization at the end of a model's name, as GGUF files and Strata write it
/// (`-iq2_xs`, `-ud-q4_k_xl`, `-sq-15`, `-nvfp4-qad`), with a revision such as `-v31` behind it.
static QUANT_TAG: LazyLock<Regex> = LazyLock::new(|| {
    let tag = r"(?i)-(?:ud-)?(?:i?q\d\w*|sq-\d+|nvfp4(?:-[a-z]+)*)(?:-v\d+)?$";
    Regex::new(tag).expect("a fixed pattern")
});

/// A run config that was read, with its paths in the versions in use.
#[derive(Debug)]
pub struct RunConfig {
    pub path: String,
    pub data: Map<String, Value>,
    /// The options of the engine.
    pub args: Vec<String>,
}

impl RunConfig {
    /// What follows `flag`, unless it is another option or nothing.
    pub fn value_of(&self, flag: &str) -> Option<&str> {
        let at = self.args.iter().position(|arg| arg == flag)?;
        let value = self.args.get(at + 1)?;
        (!value.is_empty() && !value.starts_with("--")).then_some(value)
    }

    /// The options somebody set by hand, which Strata puts on top of the others at every start.
    pub fn user_args(&self) -> Vec<String> {
        let args = self.data.get("user_args").and_then(Value::as_array);
        args.into_iter().flatten().map(text_of).collect()
    }

    /// The file of the model.
    pub fn model(&self) -> Option<String> {
        let model = pure(self.value_of("--native")?);
        set(&model).map(str::to_owned)
    }

    /// What the engine starts from when it learns which experts are used most.
    pub fn expert_profile(&self) -> Option<String> {
        self.value_of("--expert-profile").map(pure)
    }

    /// The model's name in Strata on one line. Empty without one.
    pub fn name(&self) -> String {
        let name = self.data.get("model_name").and_then(Value::as_str);
        one_line(name.unwrap_or_default())
    }

    /// The file of the picture reader. One engine runs a reader beside it, and another reads
    /// pictures itself.
    pub fn picture_reader(&self) -> Option<String> {
        match self.data.get("vision").and_then(Value::as_object) {
            Some(vision) => {
                let file = vision.get("mmproj").filter(|file| holds(file))?;
                Some(pure(&text_of(file)))
            }
            None => self.value_of("--vision").map(pure),
        }
    }

    /// Whether the engine keeps experts in all of the card's memory that is free.
    pub fn fills_the_card(&self) -> bool {
        self.value_of("--expert-cache") == Some("auto")
    }

    /// The files and folders it names: the model and all it is served with.
    pub fn named_files(&self) -> Vec<String> {
        let mut named: Vec<String> = self.picture_reader().into_iter().collect();
        let mut scaled = false;
        for arg in &self.args {
            let (flag, value) = match arg.split_once('=') {
                Some((flag, value)) if flag.starts_with("--") => (flag, value),
                _ => ("", arg.as_str()),
            };
            if scaled || flag == "--control-vector-scaled" {
                named.extend(value.split(',').map(|part| split_scale(part).0.to_owned()));
            } else {
                named.push(value.to_owned());
            }
            scaled = arg == "--control-vector-scaled";
        }
        named.retain(|file| file.starts_with('/'));
        let named: BTreeSet<_> = named.into_iter().collect();
        named.into_iter().collect()
    }

    /// Those of them that are not there: a disk that is not mounted, or a move.
    pub fn missing_files(&self) -> Vec<String> {
        let mut named = self.named_files();
        named.retain(|file| !Path::new(file).exists());
        named
    }
}

fn one_line(text: &str) -> String {
    let shown = |letter| if is_printable(letter) { letter } else { ' ' };
    collapsed(&text.chars().map(shown).collect::<String>())
}

/// Reads the run config that is served, without a look at the files it names: a model on a disk
/// that is not mounted yet still has its path.
///
/// # Errors
///
/// None is set, it cannot be read or is no run config, its model has a relative path, or it
/// chooses its own address.
pub fn read_run_config(strata: &Strata) -> Result<RunConfig, Refused> {
    if strata.mode == Role::Remote {
        return Err(refused("on_the_backend", &[]));
    }
    let Some(path) = set(&strata.run_config) else {
        return Err(refused("no_run_config", &[]));
    };
    let unread = |why: String| refused("unread", &[("path", path), ("why", &why)]);
    let text = fs::read_to_string(path).map_err(|error| unread(trouble(&error, path)))?;
    let read: Value = serde_json::from_str(&text).map_err(|error| unread(error.to_string()))?;
    let data = match current_paths(strata, &read) {
        Value::Object(data) => data,
        _ => Map::new(),
    };
    let exe = data.get("exe").and_then(Value::as_str).unwrap_or_default();
    let args = match data.get("args") {
        Some(Value::Array(args)) => Some(args.iter().map(text_of).collect()),
        _ => None,
    };
    let Some(args) = args.filter(|_| exe.starts_with("component:strata-")) else {
        return Err(refused("not_a_run_config", &[("path", path)]));
    };
    let run = RunConfig {
        path: path.to_owned(),
        data,
        args,
    };
    if let Some(model) = run.model().filter(|model| !model.starts_with('/')) {
        // A relative path is one place to the unit and another to the engine.
        let about = [("path", path), ("model", &model)];
        return Err(refused("relative_model", &about));
    }
    for flag in ["--host", "--port"] {
        let sets = |arg: &String| {
            let rest = arg.strip_prefix(flag);
            rest.is_some_and(|rest| rest.is_empty() || rest.starts_with('='))
        };
        if run.args.iter().any(sets) {
            return Err(refused("own_address", &[("path", path), ("flag", flag)]));
        }
    }
    Ok(run)
}

/// Whether the model that is served can be shown pictures.
pub fn reads_pictures(strata: &Strata) -> bool {
    if strata.mode == Role::Remote {
        return strata.remote_pictures;
    }
    let read = || read_run_config(strata).is_ok_and(|run| run.picture_reader().is_some());
    strata.pictures && read()
}

/// The name of the model that is served, or what is wrong with its run config.
pub fn model_name(strata: &Strata) -> String {
    if strata.mode == Role::Remote {
        return strata.far_model.clone();
    }
    match read_run_config(strata).map(|run| run.name()) {
        Ok(name) if name.is_empty() => "unnamed model".into(),
        Ok(name) => name,
        Err(why) => format!("no model ({why})"),
    }
}

/// The name of the model that is served as a list of models shows it: short, without the tag of
/// its quantization, each word with a capital. `None` when its run config cannot be used.
pub fn model_title(strata: &Strata) -> Option<String> {
    let name = match strata.mode {
        Role::Remote => one_line(&strata.far_model),
        _ => read_run_config(strata).ok()?.name(),
    };
    let capital = |word: &str| {
        let mut letters = word.chars();
        let first = letters.next().map(char::to_uppercase);
        let first: String = first.into_iter().flatten().collect();
        first + letters.as_str()
    };
    let name = QUANT_TAG.replace(&name, "");
    let words = name.split(|letter: char| letter == '-' || letter.is_whitespace());
    let words: Vec<_> = words.filter(|word| !word.is_empty()).map(capital).collect();
    let title = match words.join(" ") {
        title if title.is_empty() => "Unnamed model".into(),
        title => title,
    };
    let most = CONTRACT.profile.title_characters;
    if title.chars().count() <= most {
        return Some(title);
    }
    let cut: String = title.chars().take(most - 1).collect();
    Some(format!("{}\u{2026}", cut.trim_end()))
}

/// Adds every absolute path in `value`, a run config or part of one. That is more than
/// `named_files`: the options set by hand, the tokenizer and what only Strata reads.
pub fn paths_in(value: &Value, found: &mut Vec<String>) {
    match value {
        Value::Object(parts) => parts.values().for_each(|part| paths_in(part, found)),
        Value::Array(parts) => parts.iter().for_each(|part| paths_in(part, found)),
        Value::String(text) => {
            let text = match text.split_once('=') {
                Some((flag, value)) if flag.starts_with("--") => value,
                _ => text,
            };
            let parts = text.split(',').map(|part| split_scale(part).0);
            let paths = [text].into_iter().chain(parts);
            let paths = paths.filter(|path| path.starts_with('/') && !path.contains('\0'));
            found.extend(paths.map(pure));
        }
        _ => {}
    }
}
