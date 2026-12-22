//! Passwords, keys and tokens never reach a log, a title or the screen.

/// `text` without what is not seen and with its secrets masked, in this order: a character that is
/// not shown must not hide a secret that is.
pub fn redacted(text: &str) -> String {
    jarvis_secrets::masked(&jarvis_secrets::visible(text))
}

#[cfg(test)]
mod tests {
    #[test]
    fn a_coloured_key_is_masked_and_its_colour_is_gone() {
        for text in [
            "\x1b[32msk-abc123def456\x1b[0m",
            "sk-abc\x1b[1m123def456\u{200b}",
        ] {
            assert_eq!(super::redacted(text), "[redacted]");
        }
    }
}
