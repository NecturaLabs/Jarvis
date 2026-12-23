//! What is said of a call that does not run.

use jarvis_program::words::fill;
use serde::Serialize;

use crate::facts::FACTS;

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
pub struct Refusal {
    /// What the model reads.
    pub text: String,
    /// What the voice says when the model says nothing of it.
    #[serde(skip_serializing_if = "String::is_empty")]
    pub spoken: String,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub category: String,
    /// Where the text came from that the call was refused for.
    #[serde(skip_serializing_if = "String::is_empty")]
    pub source: String,
}

impl Refusal {
    /// A refusal of `contracts/gate.json`, with its `{names}` filled in.
    pub fn new(name: &str, with: &[(&str, &str)]) -> Self {
        let said = &FACTS.refused[name];
        Self {
            text: fill(&said.text, with),
            spoken: fill(&said.spoken, with),
            ..Self::default()
        }
    }
}

/// Where outside text came from, as it is said.
pub fn source(origin: &str) -> &'static str {
    FACTS
        .sources
        .get(origin)
        .unwrap_or_else(|| &FACTS.sources["other"])
}
