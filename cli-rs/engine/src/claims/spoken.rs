//! The words of an answer that are meant for the user.
use super::prose_tags;
use regex::Regex;
use std::sync::LazyLock;

/// What the model wrote for the user, without its thinking, tool markup or copied history marks.
pub fn spoken(raw: &str) -> String {
    visible(raw, false)
}

/// Results reach the model inside `<data origin="web">`. It sometimes copies that around a source.
fn unwrapped(text: String, streaming: bool) -> String {
    let tags = pattern!(
        r#"(?i)<data origin="[a-z_]*">\s*|\s*</data>|&lt;data origin="[a-z_]*"&gt;\s*|\s*&lt;/data&gt;"#
    );
    let mut out = String::new();
    let (mut from, mut open) = (0, 0usize);
    for tag in prose_tags(tags, &text) {
        if tag.as_str().trim_start().contains("/data") {
            if open == 0 {
                continue;
            }
            open -= 1;
        } else {
            open += 1;
        }
        out.push_str(&text[from..tag.start()]);
        from = tag.end();
    }
    out.push_str(&text[from..]);
    if streaming && let Some(at) = out.rfind(['<', '&']) {
        // Wait until it is clear whether this is such a tag.
        let tail = out[at..].to_ascii_lowercase();
        let tag = [
            "<data origin=\"",
            "</data>",
            "&lt;data origin=\"",
            "&lt;/data&gt;",
        ]
        .iter()
        .any(|tag| tag.starts_with(&tail) || tail.starts_with(tag) && !tag.contains('/'));
        if tag {
            out.truncate(out[..at].trim_end().len());
        }
    }
    out
}

pub(super) fn visible(raw: &str, streaming: bool) -> String {
    unwrapped(without_markup(raw, streaming), streaming)
}

/// Whether a call was written as text, so that it never ran.
pub(crate) fn has_unmade_call(raw: &str) -> bool {
    before_call(raw).1.is_some_and(|tag| !tag.starts_with("</"))
}

/// The words up to the first call that was written as text, without the thinking, and the tag of that call.
fn before_call(raw: &str) -> (String, Option<&str>) {
    let tags = pattern!(r"(?i)</?(?:think(?:ing)?|tool_call|function(?:=[^>\s]*)?)\s*>");
    let mut words = String::new();
    let mut from = 0;
    let mut hidden = 0usize;
    for tag in prose_tags(tags, raw) {
        let name = tag.as_str().to_ascii_lowercase();
        if name.starts_with("<think") {
            if hidden == 0 {
                words.push_str(&raw[from..tag.start()]);
            }
            hidden += 1;
        } else if name.starts_with("</think") {
            hidden = hidden.saturating_sub(1);
            from = tag.end();
        } else if hidden == 0 {
            words.push_str(&raw[from..tag.start()]);
            return (words, Some(tag.as_str()));
        }
    }
    if hidden == 0 {
        words.push_str(&raw[from..]);
    }
    (words, None)
}

// Tool markup written as prose never ran. Code spans in a coding answer are literal.
fn without_markup(raw: &str, streaming: bool) -> String {
    let start = raw.trim_start().to_ascii_lowercase();
    if streaming && !start.is_empty() && "[thinking]".starts_with(&start) {
        return String::new(); // Wait until it is clear what this is.
    }
    let raw = pattern!(r"(?i)^\s*\[/?think(?:ing)?\]\s*").replace(raw, "");
    let (mut words, call) = before_call(&raw);
    if call.is_some() {
        return own_words(words, streaming);
    }
    if let Some(start) = words.rfind('<') {
        let tail = words[start..].to_ascii_lowercase();
        if [
            "<tool_call>",
            "</tool_call>",
            "<function=",
            "</function>",
            "<think>",
            "</think>",
            "<thinking>",
            "</thinking>",
        ]
        .iter()
        .any(|tag| tag.starts_with(&tail))
            || (tail.starts_with("<function=") && !tail.contains('>'))
        {
            words.truncate(start);
        }
    }
    own_words(words, streaming)
}

const MARKS: &[&str] = &[
    "(answered in the chat)",
    "(answered aloud)",
    "(typed in the chat)",
    "(said aloud)",
    "(a scheduled request ran)",
    "no_action:",
];
const NOTES: &[&str] = &["[looked up:", "[actions taken:", "[system note:"];

fn note_end(words: &str) -> Option<usize> {
    let mut depth = 0;
    for (i, byte) in words.bytes().enumerate() {
        match byte {
            b'[' => depth += 1,
            b']' => depth -= 1,
            _ => continue,
        }
        if depth == 0 {
            return Some(i + 1);
        }
    }
    None
}

/// Remove only copied history prefixes and their matching closing tags, including escaped copies.
fn own_words(text: String, streaming: bool) -> String {
    let wrapper = pattern!(r#"(?i)^(?:<data origin="[a-z_]*">|&lt;data origin="[a-z_]*"&gt;)"#);
    let lower = text.to_ascii_lowercase();
    let mut rest = lower.trim();
    let mut wrappers = [0usize; 2];
    loop {
        if let Some(mark) = MARKS.iter().find(|m| rest.starts_with(**m)) {
            rest = &rest[mark.len()..];
        } else if let Some(label) = pattern!(r"^no_action\s*:").find(rest) {
            rest = &rest[label.end()..];
        } else if NOTES.iter().any(|n| rest.starts_with(n)) {
            let Some(end) = note_end(rest).or_else(|| {
                (!streaming)
                    .then(|| rest.find(']').map(|i| i + 1))
                    .flatten()
            }) else {
                return String::new();
            };
            rest = &rest[end..];
        } else if let Some(tag) = wrapper.find(rest) {
            wrappers[usize::from(rest.starts_with('&'))] += 1;
            rest = &rest[tag.end()..];
        } else if rest.starts_with("system note:") || rest.starts_with("system check:") {
            rest = rest.split_once('\n').map_or("", |(_, tail)| tail);
        } else {
            break;
        }
        rest = rest.trim_start();
    }
    if streaming
        && (MARKS
            .iter()
            .chain(NOTES)
            .chain(&["system note:", "system check:", "<data ", "&lt;data "])
            .any(|mark| mark.starts_with(rest))
            || rest.starts_with("<data ") && !rest.contains('>')
            || rest.starts_with("&lt;data ") && !rest.contains("&gt;"))
    {
        return String::new();
    }
    let start = lower.trim_end().len().saturating_sub(rest.len());
    let body = &text[start..start + rest.len()];
    if wrappers == [0, 0] {
        return body.to_owned();
    }
    let mut out = String::new();
    let mut own = [0usize; 2];
    let mut from = 0;
    let tags = pattern!(r"(?i)<(?:data(?:\s[^>]*)?|/data)>|&lt;(?:data(?:\s.*?)?|/data)&gt;");
    for tag in prose_tags(tags, body) {
        let escaped = usize::from(tag.as_str().starts_with('&'));
        if !tag.as_str().starts_with("</") && !tag.as_str().starts_with("&lt;/") {
            own[escaped] += 1;
        } else if own[escaped] > 0 {
            own[escaped] -= 1;
        } else if wrappers[escaped] > 0 {
            wrappers[escaped] -= 1;
            let before = &body[from..tag.start()];
            let after = &body[tag.end()..];
            out.push_str(before.trim_end());
            let gap = &body[tag.start() - (before.len() - before.trim_end().len())
                ..body.len() - after.trim_start().len()];
            if gap.len() > tag.len() && !after.trim_start().is_empty() {
                out.push(if gap.contains('\n') { '\n' } else { ' ' });
            }
            from = body.len() - after.trim_start().len();
            if wrappers == [0, 0] {
                break;
            }
        }
    }
    out.push_str(&body[from..]);
    if streaming {
        for tag in ["</data>", "&lt;/data&gt;"] {
            for end in (1..tag.len()).rev() {
                if out
                    .get(out.len().saturating_sub(end)..)
                    .is_some_and(|tail| tail.eq_ignore_ascii_case(&tag[..end]))
                {
                    out.truncate(out.len() - end);
                    break;
                }
            }
        }
    }
    out.trim().to_owned()
}
