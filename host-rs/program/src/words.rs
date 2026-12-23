//! Sentences of the contracts, whose names in braces are filled in.

/// Fills in each `{key}` of `words`. What is filled in is not looked at again.
pub fn fill(words: &str, with: &[(&str, &str)]) -> String {
    let mut rest = words;
    let mut filled = String::with_capacity(words.len());
    while let Some((before, after)) = rest.split_once('{') {
        filled.push_str(before);
        let (key, after) = after.split_once('}').unwrap_or((after, ""));
        if let Some((_, value)) = with.iter().find(|(name, _)| *name == key) {
            filled.push_str(value);
        }
        rest = after;
    }
    filled + rest
}

/// `text` without the space around it, and with one full stop at its end unless it ends a sentence.
/// `sentence` of `jarvis/wording.py`.
pub fn sentence(text: &str) -> String {
    let is_space = |c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c);
    let mut text = text.trim_matches(is_space);
    while text.ends_with("..") {
        text = &text[..text.len() - 1];
    }
    let is_open = !text.is_empty() && !text.ends_with(['.', '?', '!']);
    format!("{text}{}", if is_open { "." } else { "" })
}

/// What a tool says when it did not do what was asked: `line` of `jarvis/wording.py`.
pub fn line(prefix: &str, reason: &str, step: &str) -> String {
    let said = format!("{prefix}: {}", sentence(reason));
    if step.is_empty() {
        said
    } else {
        format!("{said} {}", sentence(step))
    }
}
