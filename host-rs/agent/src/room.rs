//! How much of the model's window the conversation may take (`agent/base.py`, `_memory_budget`).

use jarvis_operations::{INDEX, Operation};
use jarvis_program::pyjson::dumps;
use serde_json::Value;

use crate::limits::Limits;

/// Tokens around a message, besides its words.
const AROUND: usize = 8;
/// Tokens kept free, for the model's template and for what an estimate misses.
const MARGIN: u64 = 512;
/// The results of tools for which there must be room beside the conversation.
const RESULTS: u64 = 2;

fn of(letters: usize) -> u64 {
    (letters.div_ceil(INDEX.answer.token_characters) + AROUND) as u64
}

/// A cautious count of the tokens that the model reads for a text.
pub fn tokens(text: &str) -> u64 {
    of(text.chars().count())
}

/// The tokens for the conversation beside these `instructions` and `tools`, when the server counts
/// `ratio` for each that is counted here.
pub fn for_memory(limits: &Limits, instructions: &str, tools: &[Operation], ratio: f64) -> u64 {
    let schemas: Value = tools.iter().map(Operation::schema).collect();
    let fixed = tokens(instructions) + tokens(&dumps(&schemas));
    let window = limits
        .context_tokens
        .saturating_sub(MARGIN + limits.answer_tokens());
    let counted = |tokens: u64| (tokens as f64 / ratio) as u64;
    let room = counted(window).saturating_sub(fixed + RESULTS * of(limits.tool_text_chars));
    limits
        .memory_tokens
        .map_or(room, |wanted| counted(wanted).min(room))
}
