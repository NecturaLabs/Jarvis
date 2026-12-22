//! Passwords, keys and tokens never reach a log, a title or the screen.

/// `text` without control characters and with its secrets masked, in this order: a character that is
/// not shown must not hide a secret that is.
pub fn redacted(text: &str) -> String {
    let shown = |c: &char| !c.is_control() || matches!(c, '\n' | '\t');
    jarvis_secrets::masked(&text.chars().filter(shown).collect::<String>())
}
