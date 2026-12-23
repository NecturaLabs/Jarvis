//! The paths that Jarvis itself printed, in a listing or as the file it read, and the rest of such a
//! text, which others wrote.

use std::{collections::HashSet, sync::LazyLock};

use jarvis_grounding::{Side, is_told, plain};
use regex::Regex;

/// White space and the other characters as Python's patterns read them.
pub const SPACE: &str = r"[\s\x1c-\x1f]";

fn pattern(text: &str) -> Regex {
    Regex::new(&text.replace("{digit}", r"\p{Nd}").replace("{space}", SPACE)).expect("a pattern")
}

/// `path:12: text`, or `path-12- text` around a match.
static LINE: LazyLock<Regex> = LazyLock::new(|| pattern(r"^(.+?)(?::{digit}+(:) |-{digit}+(-) )"));
/// `path: 3`, how often a search found something in a file.
static COUNTED: LazyLock<Regex> = LazyLock::new(|| pattern(r"^(.+): {digit}+$"));
static ARTIFACT: LazyLock<Regex> = LazyLock::new(|| {
    pattern(
        r"^- (artifacts/[^/\s\x1c-\x1f]+/[^/\s\x1c-\x1f]+) \((?:markdown|code|html), [{digit},]+ bytes\)$",
    )
});
/// The size and date behind a name, or a note.
static DETAIL: LazyLock<Regex> =
    LazyLock::new(|| pattern(r"  [^\s\x1c-\x1f].*| \((?:link|unreadable)\)"));

const ARTIFACTS: &str = "artifact_list";
const FOLDER: &str = "list_dir";

/// `text.splitlines()`.
pub fn lines(text: &str) -> impl Iterator<Item = &str> {
    let mut rest = text;
    std::iter::from_fn(move || {
        if rest.is_empty() {
            return None;
        }
        let ends = |c: char| matches!(c, '\n'..='\r' | '\u{1c}'..='\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}');
        let Some((at, end)) = rest.char_indices().find(|(_, c)| ends(*c)) else {
            return Some(std::mem::take(&mut rest));
        };
        let line = &rest[..at];
        rest = &rest[at + end.len_utf8()..];
        if end == '\r' {
            rest = rest.strip_prefix('\n').unwrap_or(rest);
        }
        Some(line)
    })
}

fn told(part: &str) -> Option<String> {
    let name = plain(Side::Host, part);
    is_told(&name).then(|| name.trim().to_owned())
}

fn last(path: &str) -> &str {
    path.rsplit(['\\', '/']).next().unwrap_or(path)
}

/// A path and its last part, in plain form.
fn both(path: &str) -> impl Iterator<Item = String> {
    [path, last(path)].into_iter().filter_map(told)
}

/// The path in one line of a listing, none when the line is a note or a file's text.
fn printed<'a>(tool: &str, line: &'a str) -> Option<&'a str> {
    if line == "--" || line.starts_with("… ") || line.starts_with('(') {
        return None;
    }
    if tool == FOLDER {
        let entry = line.strip_prefix("- ")?;
        let end = DETAIL
            .find(entry)
            .map_or(entry.len(), |found| found.start());
        let path = &entry[..end];
        return Some(path.strip_suffix('/').unwrap_or(path));
    }
    if let Some(found) = LINE.captures(line) {
        return found.get(2).and(found.get(1)).map(|path| path.as_str());
    }
    let counted = COUNTED.captures(line);
    Some(
        counted
            .and_then(|found| found.get(1))
            .map_or(line, |path| path.as_str()),
    )
}

/// The paths and names a listing printed, in plain form. Of what a search found only the files count,
/// never their text. An artifact is named by its whole path alone.
pub fn printed_paths(tool: &str, text: &str) -> HashSet<String> {
    if tool == ARTIFACTS {
        let found = lines(text).filter_map(|line| ARTIFACT.captures(line));
        return found
            .map(|found| plain(Side::Host, &found[1]).trim().to_owned())
            .collect();
    }
    let space = |line: &&str| {
        !line
            .chars()
            .all(|c| jarvis_grounding::is_space(Side::Host, c))
    };
    let rest = lines(text).skip(1).filter(space); // without the heading
    rest.filter_map(|line| printed(tool, line))
        .flat_map(both)
        .collect()
}

/// The text of a listing besides the paths that Jarvis printed.
pub fn unprinted(tool: &str, text: &str) -> String {
    if tool == ARTIFACTS {
        let kept: Vec<_> = text
            .split('\n')
            .filter(|line| !ARTIFACT.is_match(line))
            .collect();
        return kept.join("\n");
    }
    let kept = text.split('\n').skip(1).filter_map(|line| {
        if tool == FOLDER {
            return Some(if line.starts_with("- ") { "" } else { line });
        }
        LINE.find(line).map(|found| &line[found.end()..])
    });
    kept.collect::<Vec<_>>().join("\n")
}

/// The path that a file was read by and its last part, in plain form.
pub fn read_path(path: &str) -> HashSet<String> {
    both(path).collect()
}

/// Whether a path, or its last part, is one that a listing printed.
pub fn is_printed(path: &str, printed: &HashSet<String>) -> bool {
    let known = |part: &str| printed.contains(plain(Side::Host, part).trim());
    known(path) || known(last(path))
}
