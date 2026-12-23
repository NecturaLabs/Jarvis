//! The words and limits of `contracts/about.json`.

use std::{collections::HashMap, sync::LazyLock};

use jarvis_settings::words::filled;
use serde::Deserialize;

#[derive(Deserialize)]
pub struct Told {
    /// The most of a file that is read.
    pub file_bytes: usize,
    /// The letters kept free beside a file's text and its path.
    pub beside_file: usize,
    /// What stands in the place of a value that is not shown.
    pub hidden: String,
    pub secret_names: SecretNames,
    said: HashMap<String, String>,
    read: HashMap<String, String>,
}

/// How the name of a setting says that it holds a secret.
#[derive(Deserialize)]
pub struct SecretNames {
    pub words: Vec<String>,
    /// A name written without a space is one of `beginnings` and one of these.
    pub endings: Vec<String>,
    pub beginnings: Vec<String>,
}

pub static TOLD: LazyLock<Told> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/about.json"))
        .expect("contracts/about.json holds every word")
});

/// A sentence about how Jarvis is set up.
pub fn say(name: &str, about: &[(&str, &str)]) -> String {
    filled(&TOLD.said[name], about)
}

/// A sentence about a file that is read.
pub fn of_file(name: &str, about: &[(&str, &str)]) -> String {
    filled(&TOLD.read[name], about)
}
