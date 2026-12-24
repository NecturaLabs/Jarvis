//! How much of the model's window the conversation may take (`agent/base.py`, `_memory_budget`).

use base64::{Engine as _, engine::general_purpose::STANDARD};
use jarvis_operations::{INDEX, Operation};
use jarvis_program::pyjson::{dumps, dumps_letters};
use jarvis_services::picture_tokens;
use serde_json::Value;

use crate::limits::Limits;

/// Tokens around a message, besides its words.
const AROUND: usize = 8;
/// Tokens kept free, for the model's template and for what an estimate misses.
const MARGIN: u64 = 512;
/// The pixels along a square of a picture that is one token.
const PATCH: u64 = 32;
/// The results of tools for which there must be room beside the conversation.
const RESULTS: u64 = 2;

fn of(letters: usize) -> u64 {
    (letters.div_ceil(INDEX.answer.token_characters) + AROUND) as u64
}

/// A cautious count of the tokens that the model reads for a text.
pub fn tokens(text: &str) -> u64 {
    of(text.chars().count())
}

/// About how many tokens a picture takes. A PNG says its size in its first bytes, and any other counts
/// as the most that one takes.
fn picture(address: &str) -> u64 {
    let most = picture_tokens();
    let start = address.strip_prefix("data:image/png;base64,");
    let start = start.and_then(|data| STANDARD.decode(data.get(..32)?).ok());
    let start = start.filter(|bytes| bytes.starts_with(b"\x89PNG\r\n\x1a\n"));
    let side = |at: usize| {
        let bytes = start.as_deref()?.get(at..at + 4)?;
        Some(u64::from(u32::from_be_bytes(bytes.try_into().ok()?)).div_ceil(PATCH))
    };
    match (side(16), side(20)) {
        (Some(wide), Some(high)) => (wide * high).clamp(1, most),
        _ => most,
    }
}

/// The same for a message, with its thinking, its calls and its pictures.
pub fn cost(message: &Value) -> u64 {
    let parts = message["content"].as_array().map_or(&[][..], Vec::as_slice);
    let pictures = parts.iter().filter(|part| part["type"] == "image_url");
    let pictures = pictures.map(|part| part["image_url"]["url"].as_str().unwrap_or_default());
    let words = |value: &Value| value.as_str().map_or(0, |words| words.chars().count());
    let between = parts.len().saturating_sub(1);
    let text = parts.iter().map(|part| words(&part["text"])).sum::<usize>() + between;
    let calls = message["tool_calls"]
        .as_array()
        .filter(|calls| !calls.is_empty());
    let calls = calls.map_or(0, |_| dumps_letters(&message["tool_calls"]).chars().count());
    of(text + words(&message["content"]) + words(&message["reasoning_content"]) + calls)
        + pictures.map(picture).sum::<u64>()
}

/// The tokens of the window that a question may have.
pub fn window(limits: &Limits) -> u64 {
    limits
        .context_tokens
        .saturating_sub(MARGIN + limits.answer_tokens())
}

/// The tokens of what each request of a conversation begins with.
pub fn fixed(instructions: &str, tools: &[Operation]) -> u64 {
    let schemas: Value = tools.iter().map(Operation::schema).collect();
    tokens(instructions) + tokens(&dumps(&schemas))
}

/// The tokens for the conversation beside so many `fixed` ones, when the server counts `ratio` for each
/// that is counted here.
pub fn for_memory(limits: &Limits, fixed: u64, ratio: f64) -> u64 {
    let counted = |tokens: u64| (tokens as f64 / ratio) as u64;
    let room = counted(window(limits)).saturating_sub(fixed + RESULTS * of(limits.tool_text_chars));
    limits
        .memory_tokens
        .map_or(room, |wanted| counted(wanted).min(room))
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    /// The first bytes of a PNG of that size, which are all that is read of it.
    fn png(wide: u32, high: u32) -> String {
        let sides = [wide.to_be_bytes(), high.to_be_bytes()].concat();
        let start = [b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR", &sides[..]].concat();
        format!("data:image/png;base64,{}", STANDARD.encode(start))
    }

    /// How many tokens a message with these pictures has more than its words alone.
    fn pictures(addresses: &[&str]) -> u64 {
        let looks = addresses
            .iter()
            .map(|address| json!({"type": "image_url", "image_url": {"url": address}}));
        let words = [json!({"type": "text", "text": "look"})];
        let shown = json!({"role": "user", "content": looks.chain(words).collect::<Value>()});
        // One letter lies between two parts.
        let words = format!("{}look", "\n".repeat(addresses.len()));
        cost(&shown) - cost(&json!({"role": "user", "content": words}))
    }

    #[test]
    fn a_message_costs_its_words_and_each_picture_by_its_size() {
        let frame = png(1280, 720);
        assert_eq!(pictures(&[]), 0);
        assert_eq!(pictures(&[&frame, &frame]), 2 * 40 * 23);
        assert_eq!(pictures(&[&png(1, 1)]), 1);
        let most = picture_tokens();
        assert_eq!(pictures(&[&png(100_000, 100_000)]), most);
        for unread in [
            "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJ",
            "data:image/png;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEA",
            "data:image/png;base64,%%%",
            "https://pictures.example/a.png",
        ] {
            assert_eq!(pictures(&[unread]), most, "{unread}");
        }
    }
}
