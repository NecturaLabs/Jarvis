//! Commands that would carry a password. The engine masks them and the local tools refuse them.
#![forbid(unsafe_code)]
use regex::Regex;
use std::sync::LazyLock;

static SUDO: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?:^|[|;&\n])\s*!?\s*(?:[^\s|;&]*/)?sudo(?:\s|$)([^\n|;&]*)").unwrap()
});
static PASSWORD_OPTION: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?:^|\s)(?:--stdin\b|-[a-zA-Z]*S)").unwrap());
static ENV_ASSIGN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[A-Za-z_][A-Za-z_0-9]*=").unwrap());

const SHORT_VALUE: &[u8] = b"aCDghpRrtTUu";
const LONG_VALUE: &[&str] = &[
    "--auth-type",
    "--chdir",
    "--chroot",
    "--close-from",
    "--command-timeout",
    "--group",
    "--host",
    "--other-user",
    "--prompt",
    "--role",
    "--type",
    "--user",
];

fn sudo_option(word: &str) -> (bool, bool) {
    if word.starts_with("--") {
        let (name, has_eq) = match word.split_once('=') {
            Some((n, _)) => (n, true),
            None => (word, false),
        };
        return (name == "--stdin", LONG_VALUE.contains(&name) && !has_eq);
    }
    let flags = &word.as_bytes()[1..];
    for (index, &flag) in flags.iter().enumerate() {
        if flag == b'S' {
            return (true, false);
        }
        if SHORT_VALUE.contains(&flag) {
            return (false, index == flags.len() - 1);
        }
    }
    (false, false)
}

fn split_posix(input: &str) -> Option<Vec<String>> {
    let mut words = Vec::new();
    let mut buf = String::new();
    let mut started = false;
    let mut quote: Option<char> = None;
    for ch in input.chars() {
        if let Some(q) = quote {
            if ch == q {
                quote = None;
            } else {
                buf.push(ch);
            }
            continue;
        }
        if matches!(ch, '\'' | '"') {
            quote = Some(ch);
            started = true;
            continue;
        }
        if ch.is_whitespace() {
            if started {
                words.push(std::mem::take(&mut buf));
                started = false;
            }
            continue;
        }
        started = true;
        buf.push(ch);
    }
    if quote.is_some() {
        return None;
    }
    if started {
        words.push(buf);
    }
    Some(words)
}

fn sudo_stdin(args: &str) -> bool {
    if args
        .chars()
        .any(|c| matches!(c, '$' | '`' | '<' | '>' | '(' | ')' | '\\'))
    {
        return PASSWORD_OPTION.is_match(args);
    }
    let Some(words) = split_posix(args) else {
        return PASSWORD_OPTION.is_match(args);
    };
    let mut iter = words.into_iter();
    while let Some(word) = iter.next() {
        if ENV_ASSIGN.is_match(&word) {
            continue;
        }
        if !word.starts_with('-') || matches!(word.as_str(), "-" | "--") {
            break;
        }
        let (reads_stdin, takes_value) = sudo_option(&word);
        if reads_stdin {
            return true;
        }
        if takes_value {
            let _ = iter.next();
        }
    }
    false
}

/// Detect commands requesting password input through standard input.
pub fn credential_input(text: &str) -> bool {
    SUDO.captures_iter(text)
        .any(|c| c.get(1).is_some_and(|m| sudo_stdin(m.as_str())))
}
