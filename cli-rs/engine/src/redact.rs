//! Passwords, keys and tokens never reach a log, a title or the screen.
use regex::Regex;

pub fn redacted(text: &str) -> String {
    static MASK: std::sync::LazyLock<Regex> = std::sync::LazyLock::new(|| {
        Regex::new(r"(?is)-----BEGIN[A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END[A-Z0-9 ]*PRIVATE KEY-----|$)|\b(?:\w*token|\w*api[_-]?key|\w*password|\w*secret)=[^/\\\s]+|\bbearer +[A-Za-z0-9._~+/-]{16,}=*|(?:gh[pousr]_|github_pat_|sk-|xox[abprs]-)[a-z0-9_-]{10,}|A[KS]IA[0-9A-Z]{16}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}|://[^\s:/@]+:[^\s/@]+@").unwrap()
    });
    if jarvis_secrets::credential_input(text) {
        return "[redacted]".into();
    }
    MASK.replace_all(text, "[redacted]")
        .chars()
        .filter(|&c| !c.is_control() || matches!(c, '\n' | '\t'))
        .collect()
}

/// Whether a field of this name holds a password or key. Its value alone may not look like one.
pub(crate) fn secret(field: &str) -> bool {
    static NAME: std::sync::LazyLock<Regex> = std::sync::LazyLock::new(|| {
        Regex::new(r"(?i)(?:passw(?:or)?d|passphrase|pwd|token|secret|authorization|cookie|credentials?|(?:api|secret|private|access|auth)[_-]?key)$").unwrap()
    });
    NAME.is_match(field.trim())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn redacted_masks_sudo_stdin_without_flagging_downstream_program_flags() {
        assert_eq!(redacted("sudo pacman -Syu"), "sudo pacman -Syu");
        assert_eq!(redacted("echo pw | sudo -S true"), "[redacted]");
        assert_eq!(redacted("sudo -S $SECRET"), "[redacted]");
    }
}
