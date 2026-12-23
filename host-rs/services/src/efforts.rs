//! How hard the model thinks, in its own words (`jarvis/efforts.py`).
//!
//! The user picks one of Jarvis's efforts, the same for every model. A model whose chat template
//! checks the effort against a list of words gets one of those, spread from its least to its most.

use std::{fs, path::Path, sync::LazyLock};

use regex::Regex;
use serde::Deserialize;
use serde_json::Value;

use crate::{
    runconfig::read_run_config,
    strata::{Role, Strata, set},
};

/// The words that a template may use, least first.
static KNOWN: LazyLock<Vec<String>> = LazyLock::new(|| {
    #[derive(Deserialize)]
    struct Doctor {
        efforts: Vec<String>,
    }
    let doctor = include_str!("../../../contracts/doctor.json");
    let doctor: Doctor = serde_json::from_str(doctor).expect("the contracts are JSON");
    doctor.efforts
});
/// The template checks the effort against its words.
static CHECKED: LazyLock<Regex> = LazyLock::new(|| {
    let checked = r"reasoning_effort\s+(?:not\s+)?in\s+[(\[]([^)\]]*)[)\]]";
    Regex::new(checked).expect("a fixed pattern")
});
static WORD: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"['"]([A-Za-z_]+)['"]"#).expect("a fixed pattern"));

/// The efforts of a model that has its own, least first.
#[derive(Debug, PartialEq, Eq)]
pub struct Efforts(pub Vec<String>);

impl Efforts {
    /// What Jarvis's low, medium and high are sent as.
    pub fn sent(&self) -> [&str; 3] {
        let last = self.0.len() - 1;
        [0, last.div_ceil(2), last].map(|at| self.0[at].as_str())
    }
}

/// The efforts of the model that `strata` serves. `None` for one that takes Jarvis's own words, or
/// whose template cannot be read.
pub fn of(strata: &Strata) -> Option<Efforts> {
    let far = strata.mode == Role::Remote && set(&strata.run_config).is_some();
    let here = far.then(|| Strata {
        mode: Role::Local,
        ..strata.clone()
    });
    let run = read_run_config(here.as_ref().unwrap_or(strata)).ok()?;
    let efforts = in_template(&template(Path::new(run.tokenizer()?))?)?;
    (efforts != ["low", "medium", "high"]).then_some(Efforts(efforts))
}

fn in_template(template: &str) -> Option<Vec<String>> {
    let checked = CHECKED.captures(template)?;
    let words = WORD.captures_iter(checked.get(1)?.as_str());
    let words: Vec<_> = words.map(|word| word[1].to_lowercase()).collect();
    let known = KNOWN.iter().filter(|known| words.contains(known));
    let known: Vec<_> = known.cloned().collect();
    (!known.is_empty()).then_some(known)
}

/// The chat template in the folder of a tokenizer.
fn template(tokenizer: &Path) -> Option<String> {
    let file = tokenizer.join("chat_template.jinja");
    if file.is_file() {
        return fs::read_to_string(file).ok();
    }
    let settings = fs::read_to_string(tokenizer.join("tokenizer_config.json")).ok()?;
    let settings: Value = serde_json::from_str(&settings).ok()?;
    match settings.get("chat_template")? {
        Value::String(template) => Some(template.clone()),
        // Named ones: the one that is used without a name.
        Value::Array(named) => {
            let is_default = |one: &&Value| one.get("name").is_some_and(|name| name == "default");
            let template = named.iter().find(is_default)?.get("template")?;
            template.as_str().map(str::to_owned)
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn jarviss_efforts_are_spread_over_the_models() {
        let sent = |words: &str| {
            let checks = format!("{{% if reasoning_effort not in [{words}] %}}");
            in_template(&checks).map(|known| Efforts(known).sent().map(str::to_owned))
        };
        // As `Routing.route` in Python gives them.
        for (words, wanted) in [
            ("'xhigh', 'off', 'low', 'High'", ["low", "high", "xhigh"]),
            ("'high'", ["high", "high", "high"]),
            ("'low', 'high'", ["low", "high", "high"]),
            ("'max','xhigh','low','medium'", ["low", "xhigh", "max"]),
            (
                "'minimal','low','medium','high','max'",
                ["minimal", "medium", "max"],
            ),
        ] {
            assert_eq!(sent(words), Some(wanted.map(str::to_owned)), "{words}");
        }
        assert_eq!(sent("'off'"), None);
        assert_eq!(in_template("no check"), None);
    }
}
