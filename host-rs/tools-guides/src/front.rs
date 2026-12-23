//! What stands between the `---` lines a guide opens with. Its three kinds are read by three rules.

use std::collections::HashMap;

use jarvis_tools_web::text::is_space;

use crate::text::{cut_with_word, printable, strip};

/// Splits a guide of Jarvis's own or the user's into its head and its body.
fn split(text: &str) -> Option<(&str, &str)> {
    text.strip_prefix("---\n")?.split_once("\n---\n")
}

/// What follows the first line that begins with `key`, up to the end of `head`.
fn after<'a>(head: &'a str, key: &str) -> Option<&'a str> {
    let mut at = 0;
    for line in head.split_inclusive('\n') {
        if line.starts_with(key) {
            return Some(&head[at + key.len()..]);
        }
        at += line.len();
    }
    None
}

fn first_line(text: &str) -> &str {
    text.split('\n').next().unwrap_or_default()
}

/// The description, the needed tools and the body of a guide of Jarvis's own or the user's.
pub fn plain(text: &str) -> Option<(String, String, String)> {
    let (head, body) = split(text)?;
    let after_key = after(head, "description:")?;
    // It may stand on a later line. Of blanks alone Python takes one, and nothing of line ends alone.
    let said = after_key.trim_start_matches(is_space);
    if said.is_empty() && after_key.chars().all(|letter| letter == '\n') {
        return None;
    }
    let needs = after(head, "requires:").map(first_line).unwrap_or_default();
    Some((
        strip(first_line(said)).to_owned(),
        needs.to_owned(),
        body.to_owned(),
    ))
}

/// The description of one of Omarchy's guides, on one line, empty without one.
pub fn omarchy(text: &str, limit: usize) -> String {
    let Some(rest) = split(text).and_then(|(head, _)| after(head, "description:")) else {
        return String::new();
    };
    let value = strip(first_line(rest));
    let value = match value {
        ">" | ">-" | ">+" | "|" | "|-" | "|+" | "" => {
            let lines = rest.split('\n').skip(1);
            let block = lines.take_while(|line| line.is_empty() || line.starts_with(is_space));
            block.map(strip).collect::<Vec<_>>().join(" ")
        }
        value => unquoted(value).to_owned(),
    };
    cut_with_word(printable(&value), limit)
}

fn unquoted(value: &str) -> &str {
    let within = |quote| value.strip_prefix(quote)?.strip_suffix(quote);
    within('"').or_else(|| within('\'')).unwrap_or(value)
}

/// The keys and the body of a plugin's guide. A value may be a `>` or `|` block.
pub fn plugin(text: &str) -> Option<(HashMap<String, String>, String)> {
    let text = text.strip_prefix('\u{feff}').unwrap_or(text);
    let text = text.replace("\r\n", "\n");
    let rest = text.strip_prefix("---\n")?;
    let (head, body) = rest.match_indices("\n---").find_map(|(at, mark)| {
        let after = rest[at + mark.len()..].trim_start_matches([' ', '\t']);
        let body = if after.is_empty() {
            after
        } else {
            after.strip_prefix('\n')?
        };
        Some((&rest[..at], body))
    })?;
    let mut keys = HashMap::new();
    let mut lines = head.split('\n').peekable();
    while let Some(line) = lines.next() {
        let Some((key, value)) = line.split_once(':').filter(|(key, _)| is_key(key)) else {
            continue;
        };
        let mut block = Vec::new();
        while let Some(line) =
            lines.next_if(|line| strip(line).is_empty() || line.starts_with([' ', '\t']))
        {
            block.push(strip(line));
        }
        let value = strip(value);
        let value = match value {
            ">" | ">-" | ">+" => strip(&block.join(" ")).to_owned(),
            "|" | "|-" | "|+" => strip(&block.join("\n")).to_owned(),
            value => unquoted(value).to_owned(),
        };
        keys.insert(key.to_owned(), value);
    }
    Some((keys, body.to_owned()))
}

fn is_key(key: &str) -> bool {
    key.starts_with(|first: char| first.is_ascii_alphabetic())
        && key
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
}
