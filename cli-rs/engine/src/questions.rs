//! Questions with choices at the end of a reply.
use std::collections::VecDeque;

/// The questions that end a reply, each with its choices, the recommended one first.
pub fn questions(text: &str) -> Option<VecDeque<(String, Vec<String>)>> {
    let text = text
        .trim()
        .replace("\r\n", "\n")
        .replace("?\n\n1. ", "?\n1. ");
    let mut lines = text.lines().peekable();
    let mut spaced = String::new();
    while let Some(line) = lines.next() {
        if line.trim().ends_with('?') && lines.peek().is_some_and(|l| l.starts_with("1. ")) {
            spaced.push('\n');
        }
        spaced.push_str(line);
        spaced.push('\n');
    }
    let blocks: Vec<_> = spaced
        .split("\n\n")
        .map(str::trim)
        .filter(|block| !block.is_empty())
        .collect();
    let start = blocks.iter().position(|b| b.contains(" (Recommended)"))?;
    let mut found = VecDeque::new();
    for block in &blocks[start..] {
        let mut lines = block.lines().map(str::trim);
        let title = lines.next()?;
        if !title.ends_with('?') || title.starts_with(['/', '!']) || found.len() >= 5 {
            return None;
        }
        let mut labels = vec![];
        for (i, line) in lines.enumerate() {
            let raw = line.strip_prefix(&format!("{}. ", i + 1))?;
            if raw.ends_with(" (Recommended)") != (i == 0) {
                return None;
            }
            let label = raw.trim_end_matches(" (Recommended)").trim().to_owned();
            if label.is_empty() || labels.contains(&label) || labels.len() >= 8 {
                return None;
            }
            labels.push(label);
        }
        if labels.len() < 3 {
            return None;
        }
        found.push_back((title.to_owned(), labels));
    }
    Some(found)
}

/// Whether the interface turns this reply into a selection menu.
pub fn asks(reply: &str) -> bool {
    questions(reply).is_some()
}
