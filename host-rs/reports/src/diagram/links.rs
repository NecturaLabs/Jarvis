//! The links between the nodes of a flowchart: `-->`, `-- words -->`, `-.->|words|`, `<==>` and their kin.

use super::words;

const LONGEST_LABEL: usize = 80;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Line {
    Solid,
    Dashed,
    Thick,
    Hidden,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum End {
    Arrow,
    Circle,
    Cross,
}

#[derive(Clone, Debug)]
pub struct Link {
    pub line: Line,
    pub end: Option<End>,
    pub both: bool,
    pub label: String,
}

fn is_word(c: Option<char>) -> bool {
    c.is_some_and(|c| c.is_alphanumeric() || c == '_')
}

/// What stands after `length` bytes of a line: its end, and the bytes up to there.
fn end_of(rest: &str, length: usize) -> Option<(End, usize)> {
    let mut after = rest[length..].chars();
    let end = match after.next()? {
        '>' => return Some((End::Arrow, length + 1)),
        'o' => End::Circle,
        'x' => End::Cross,
        _ => return None,
    };
    (!is_word(after.next())).then_some((end, length + 1))
}

fn run(text: &str, of: char) -> usize {
    text.len() - text.trim_start_matches(of).len()
}

/// The end of a link of dashes or equals signs at the start of `rest`.
fn straight(rest: &str, of: char) -> Option<(Option<End>, usize)> {
    let long = run(rest, of);
    if long >= 2
        && let Some((end, length)) = end_of(rest, long)
    {
        return Some((Some(end), length));
    }
    (long >= 3).then_some((None, long))
}

/// The end of a dotted link, from its dots on.
fn dotted(rest: &str) -> Option<(Option<End>, usize)> {
    let dots = run(rest, '.');
    if dots == 0 || !rest[dots..].starts_with('-') {
        return None;
    }
    Some(match end_of(rest, dots + 1) {
        Some((end, length)) => (Some(end), length),
        None => (None, dots + 1),
    })
}

fn whole(rest: &str) -> Option<(Line, Option<End>, usize)> {
    if let Some((end, length)) = straight(rest, '-') {
        return Some((Line::Solid, end, length));
    }
    if let Some((end, length)) = straight(rest, '=') {
        return Some((Line::Thick, end, length));
    }
    if let Some((end, length)) = rest.strip_prefix('-').and_then(dotted) {
        return Some((Line::Dashed, end, length + 1));
    }
    let hidden = run(rest, '~');
    (hidden >= 3).then_some((Line::Hidden, None, hidden))
}

/// A link with its words within: `-- words -->`.
fn parted(rest: &str) -> Option<(Line, Option<End>, usize, &str)> {
    let line = match rest.get(..2)? {
        "-." => Line::Dashed,
        "--" => Line::Solid,
        "==" => Line::Thick,
        _ => return None,
    };
    let from = after_quotes(rest, 2)?;
    for (at, _) in rest[from..].char_indices() {
        let here = &rest[from + at..];
        let closes = match line {
            Line::Dashed => dotted(here),
            Line::Thick => straight(here, '='),
            _ => straight(here, '-'),
        };
        if let Some((end, length)) = closes {
            return Some((line, end, from + at + length, &rest[2..from + at]));
        }
    }
    None
}

/// The place after a quoted text at `from`, or `from` when nothing is quoted there.
pub fn after_quotes(text: &str, from: usize) -> Option<usize> {
    let rest = text[from..].trim_start();
    let Some(inside) = rest.strip_prefix('"') else {
        return Some(from);
    };
    let start = text.len() - inside.len();
    Some(start + inside.find('"')? + 1)
}

/// The link at the start of `text`, and how long it is.
pub fn read(text: &str) -> Option<(Link, usize)> {
    let begins = |mark: char| {
        let rest = text.strip_prefix(mark)?;
        let is_link = ["--", "-.", "=="].iter().any(|line| rest.starts_with(line));
        is_link.then_some(rest)
    };
    let started = begins('<').or_else(|| begins('o')).or_else(|| begins('x'));
    let rest = started.unwrap_or(text);
    let before = text.len() - rest.len();
    let (line, end, mut length, mut label) = match whole(rest) {
        Some((line, end, length)) => (line, end, length, ""),
        None => parted(rest)?,
    };
    let after = rest[length..].trim_start();
    if let Some(inside) = after.strip_prefix('|') {
        let from = after_quotes(inside, 0)?;
        let close = from + inside[from..].find('|')?;
        label = &inside[..close];
        length = rest.len() - inside.len() + close + 1;
    }
    let label = words(label);
    let link = Link {
        line,
        end,
        both: started.is_some() && end.is_some(),
        label,
    };
    (link.label.chars().count() <= LONGEST_LABEL).then_some((link, before + length))
}
