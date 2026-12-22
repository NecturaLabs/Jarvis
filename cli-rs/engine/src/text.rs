//! Text made safe to put in a prompt or on a screen.

/// So that nothing inside `text` can close the `<data>` around it.
pub fn inert(text: &str) -> String {
    text.replace('<', "&lt;").replace('>', "&gt;")
}

/// Without control and direction characters, which could hide or reorder what is shown.
pub fn clean(value: &str) -> String {
    value
        .chars()
        .filter(|&c| {
            (!c.is_control() || matches!(c, '\n' | '\t'))
                && !matches!(c,'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}')
        })
        .collect()
}
