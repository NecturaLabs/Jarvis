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
