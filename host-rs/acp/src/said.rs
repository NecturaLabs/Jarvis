//! What Jarvis says here by itself, from `contracts/acp.json`.

use jarvis_contracts::Json;
use jarvis_program::words::fill;

pub const ACP: Json = Json::new(include_str!("../../../contracts/acp.json"));
pub const LIMITS: Json = ACP.at("limits");
pub const WAITS: Json = ACP.at("waits");
pub const SAID: Json = ACP.at("said");
pub const REFUSED: Json = ACP.at("refused");
pub const ERRORS: Json = ACP.at("errors");
/// Between a reply and what follows it.
pub const APART: &str = "\n\n";

/// A sentence with its names filled in.
pub fn say(words: Json, with: &[(&str, &str)]) -> String {
    fill(words.words(), with)
}
