//! Where a saved artifact is kept in a workspace, and what its file is.
//! `contracts/cases/artifacts.json` holds the server's Python to the same.

use crate::{CHOICES, Json, LIMITS};

pub const CATEGORIES: [&str; 5] = CHOICES.at("artifact_category").names();
pub const KINDS: [&str; 3] = CHOICES.at("artifact_kind").names();
/// What can be made anew: a kind of file, or a report or plan, whose page our code writes.
pub const MADE: [&str; 4] = CHOICES.at("artifact_made").names();
const ARTIFACT: Json = LIMITS.at("artifact");
/// The most bytes of an artifact.
pub const LARGEST: usize = ARTIFACT.at("bytes").whole();
pub const LONGEST_TITLE: usize = ARTIFACT.at("title_characters").whole();
const LONGEST_NAME: usize = ARTIFACT.at("name_characters").whole();
const LONGEST_SLUG: usize = ARTIFACT.at("slug_characters").whole();
const MARKDOWN: [&str; 2] = CHOICES.at("kind_extension").at("markdown").list();
const HTML: [&str; 2] = CHOICES.at("kind_extension").at("html").list();
const CODE: [(&str, &str); 33] = CHOICES.at("code_extension").pairs();

/// Whether `path` is one an artifact may have: `artifacts/<category>/<name>`.
pub fn is_path(path: &str) -> bool {
    let mut parts = path.split('/');
    let (Some("artifacts"), Some(category), Some(name), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return false;
    };
    CATEGORIES.contains(&category)
        && !name.contains("..")
        && name.len() <= LONGEST_NAME
        && name.starts_with(|first: char| first.is_ascii_alphanumeric())
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"_.-".contains(&byte))
}

/// A title as the name of a file, from its letters with their accents apart (NFKD).
pub fn slug(decomposed: impl Iterator<Item = char>) -> String {
    let mut slug = String::new();
    for letter in decomposed.filter(char::is_ascii) {
        if slug.len() == LONGEST_SLUG {
            break;
        }
        if letter.is_ascii_alphanumeric() {
            slug.push(letter.to_ascii_lowercase());
        } else if !slug.is_empty() && !slug.ends_with('-') {
            slug.push('-');
        }
    }
    slug.truncate(slug.trim_end_matches('-').len());
    if slug.is_empty() {
        slug.push_str("untitled");
    }
    slug
}

/// What the name of a new file ends in, `None` for an unknown kind.
pub fn extension(kind: &str, language: &str) -> Option<&'static str> {
    match kind {
        "markdown" => Some(MARKDOWN[0]),
        "html" | "report" | "plan" => Some(HTML[0]), // our code writes the page of the last two
        "code" => {
            let language = language.trim().to_lowercase();
            let known = CODE.iter().find(|(name, _)| *name == language);
            Some(known.map_or("txt", |(_, extension)| extension))
        }
        _ => None,
    }
}

/// What a file is shown as, by its name.
pub fn kind(path: &str) -> &'static str {
    let (_, end) = path.rsplit_once('.').unwrap_or_default();
    let end = end.to_lowercase();
    if MARKDOWN.contains(&end.as_str()) {
        "markdown"
    } else if HTML.contains(&end.as_str()) {
        "html"
    } else {
        "code"
    }
}

#[cfg(test)]
mod tests {
    use serde_json::Value;

    use super::*;

    #[test]
    fn names_and_kinds_are_the_servers() {
        let cases: Value =
            serde_json::from_str(include_str!("../../../contracts/cases/artifacts.json")).unwrap();
        let list = |name: &str| cases[name].as_array().unwrap().clone();
        for case in list("slugs") {
            // Their letters with accents are written apart, as Unicode's NFKD has them.
            let title = case[0].as_str().unwrap();
            assert_eq!(slug(title.chars()), case[1], "{title:?}");
        }
        for case in list("extensions") {
            let [kind, language] = [0, 1].map(|at| case[at].as_str().unwrap());
            assert_eq!(extension(kind, language).unwrap(), case[2], "{case}");
        }
        for case in list("kinds") {
            assert_eq!(kind(case[0].as_str().unwrap()), case[1], "{case}");
        }
        for (name, is_one) in [("paths", true), ("no_paths", false)] {
            for path in list(name) {
                assert_eq!(is_path(path.as_str().unwrap()), is_one, "{path}");
            }
        }
        assert_eq!(slug("a".repeat(200).chars()).len(), LONGEST_SLUG);
        let cut = format!("{}-b", "a".repeat(LONGEST_SLUG - 1));
        assert_eq!(slug(cut.chars()), "a".repeat(LONGEST_SLUG - 1));
        for (length, fits) in [(LONGEST_NAME, true), (LONGEST_NAME + 1, false)] {
            assert_eq!(
                is_path(&format!("artifacts/notes/{}", "a".repeat(length))),
                fits
            );
        }
    }
}
