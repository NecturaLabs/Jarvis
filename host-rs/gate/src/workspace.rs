//! Whose words name a file in a web chat's workspace.

use std::sync::LazyLock;

use jarvis_grounding::{Side, Unsaid, casefold, is_letter, is_space, plain};
use jarvis_settings::words::is_printable;
use regex::Regex;

use crate::{
    Heard, Request,
    facts::FACTS,
    listing::{SPACE, lines},
    path::Pure,
};

/// Where the text came from that names a target the user did not; nothing when none does.
pub fn source<'a>(value: &str, root: &str, request: &'a Request) -> Option<&'a str> {
    let folder = Pure::new(root);
    let target = folder.join(value);
    let Some(relative) = target.below(&folder).filter(|_| !target.has_dots()) else {
        return Some("file");
    };
    if !request.lost.is_empty() {
        return Some("file");
    }
    let whole = target.text();
    let owner = request.owner();
    let names = [&*relative, &format!("./{relative}"), &whole];
    if names.iter().any(|name| is_named(&owner, name)) {
        return None;
    }
    let names_it = |heard: &&Heard| {
        mentions(heard, root, &whole, &relative)
            && !is_imported(heard, &target, &whole, request, &owner)
    };
    let found = request.heard.iter().find(names_it);
    found.map(|heard| heard.origin.as_str())
}

/// Whether a value came from text that others wrote, and the user did not say it.
pub fn is_from_outside(value: &str, request: &Request) -> bool {
    let unsaid = Unsaid::new(Side::Host, value, &request.owner());
    !unsaid.is_empty() && request.heard.iter().any(|heard| unsaid.is_in(&heard.text))
}

/// Outside text with its angle brackets spelled out, as the model read it.
fn inert(text: &str) -> String {
    text.replace('<', "&lt;").replace('>', "&gt;")
}

/// Whether a text names the target, besides the listing's own line for it.
fn mentions(heard: &Heard, root: &str, target: &str, relative: &str) -> bool {
    let mut text = heard.text.clone();
    if heard.listing && heard.origin == "file" {
        text.clone_from(&heard.prose);
        for entry in &heard.entries {
            if entry.namespace != root || entry.path != target {
                text.push('\n');
                text.push_str(&entry.spelling);
            }
        }
    }
    let displayed = inert(&text);
    if displayed != text {
        text = format!("{text}\n{displayed}");
    }
    let folded = plain(Side::Host, &text);
    [relative.to_owned(), inert(relative)]
        .iter()
        .any(|spelling| {
            let last = spelling.rsplit('/').next().unwrap_or(spelling);
            let last = plain(Side::Host, last);
            !last.trim().is_empty() && folded.contains(&last)
                || Unsaid::new(Side::Host, spelling, "").is_in(&text)
        })
}

/// The words of a text, where a quoted phrase is one, with the signs next to it.
fn tokens(words: &str) -> Vec<&str> {
    let quotes = &FACTS.compared.quotes;
    let letter = |c: Option<char>| c.is_some_and(|c| is_letter(Side::Host, c));
    let (mut found, mut start, mut closing, mut before) = (vec![], 0, None, None);
    let mut signs = words.char_indices().peekable();
    while let Some((at, sign)) = signs.next() {
        let inside = matches!(sign, '\'' | '\u{2019}')
            && letter(before)
            && letter(signs.peek().map(|(_, next)| *next));
        before = Some(sign);
        if inside {
            continue;
        }
        if closing.is_some() {
            if closing == Some(sign) {
                closing = None;
            }
        } else if let Some(end) = quotes.get(&sign) {
            closing = Some(*end);
        } else if is_space(Side::Host, sign) {
            found.push(&words[start..at]);
            start = at + sign.len_utf8();
        }
    }
    if closing.is_none() {
        found.push(&words[start..]);
    }
    found.retain(|token| !token.is_empty());
    found
}

/// Whether the user wrote this whole path, spelled as it is.
fn is_named(words: &str, path: &str) -> bool {
    let quotes = &FACTS.compared.quotes;
    let quote = |c: char| quotes.iter().any(|(open, close)| c == *open || c == *close);
    if !path.chars().all(is_printable) || path.contains(quote) {
        return false;
    }
    let bare = !path.chars().any(|c| is_space(Side::Host, c));
    let is = |token: &str| {
        bare && token == path
            || quotes.iter().any(|(open, close)| {
                let rest = token
                    .strip_prefix(*open)
                    .and_then(|rest| rest.strip_suffix(*close));
                rest == Some(path)
            })
    };
    let ends = [".", ",", ";", ":", "!", "?"];
    tokens(words).into_iter().any(|token| {
        is(token)
            || ends
                .iter()
                .any(|end| token.strip_suffix(end).is_some_and(is))
    })
}

fn pattern(text: &str) -> Result<Regex, regex::Error> {
    let text = text.replace("{space}", SPACE);
    Regex::new(&text.replace("{word}", r"[\p{L}\p{N}_]"))
}

/// A path with a folder and an ending in the user's words.
static A_PATH: LazyLock<Regex> = LazyLock::new(|| {
    pattern(r"(?:^|{space})[^\s\x1c-\x1f]+/[^/\s\x1c-\x1f]+\.{word}+").expect("a pattern")
});

/// Whether a file that the request read only imports the target, which it listed and read on its own.
fn is_imported(heard: &Heard, target: &Pure, whole: &str, request: &Request, owner: &str) -> bool {
    let [source] = &heard.entries[..] else {
        return false;
    };
    let read = |path: &str| request.inspected.contains(path);
    if !read(whole) || source.source != "read_file" || !read(&source.path) || heard.prose.is_empty()
    {
        return false;
    }
    let mut entries = request.heard.iter().flat_map(|heard| &heard.entries);
    if !entries.any(|entry| entry.path == whole && entry.source == "list_dir")
        || A_PATH.is_match(owner)
    {
        return false;
    }
    let Some(dependency) = target.below(&Pure::new(&source.path).parent()) else {
        return false;
    };
    let import = format!(
        r#"^{{space}}*import{{space}}+(?:[\p{{L}}\p{{N}}_{{}}, *]+{{space}}+from{{space}}+)?['"]\./{}['"];?{{space}}*$"#,
        regex::escape(&dependency)
    );
    let Ok(import) = pattern(&import) else {
        return false;
    };
    let name = casefold(target.name());
    let mentions = lines(&heard.prose).filter(|line| casefold(line).contains(&name));
    let mut mentions = mentions.peekable();
    mentions.peek().is_some() && mentions.all(|line| import.is_match(line))
}
