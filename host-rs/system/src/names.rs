//! Names matched with shell-style patterns as Python's `fnmatch` matches them.

use std::ffi::OsStr;

use unicode_normalization::UnicodeNormalization;

/// A name as text: every byte that is no part of a character counts as one.
pub fn text(name: &OsStr) -> String {
    let mut text = String::with_capacity(name.len());
    for chunk in name.as_encoded_bytes().utf8_chunks() {
        text.push_str(chunk.valid());
        text.extend(chunk.invalid().iter().map(|_| '\u{fffd}'));
    }
    text
}

/// The one form a rule and a file's name are compared in: an accent is stored with its letter or
/// apart from it, and both look the same.
pub fn one_form(text: &str) -> String {
    text.nfc().collect()
}

/// `str.casefold`.
pub fn folded(text: &str) -> String {
    let mut folded = String::with_capacity(text.len());
    let mut rest = text;
    // Each letter is folded by itself, so only the few that are not ASCII go the slow way.
    while !rest.is_empty() {
        let plain = rest.bytes().position(|byte| !byte.is_ascii());
        let (plain, after) = rest.split_at(plain.unwrap_or(rest.len()));
        let start = folded.len();
        folded.push_str(plain);
        folded[start..].make_ascii_lowercase();
        let other = after.bytes().position(|byte| byte.is_ascii());
        let (other, after) = after.split_at(other.unwrap_or(after.len()));
        if !other.is_empty() {
            folded.push_str(&caseless::default_case_fold_str(other));
        }
        rest = after;
    }
    folded
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum Part {
    Star,
    One(char),
    Set {
        not: bool,
        ranges: Vec<(char, char)>,
    },
}

impl Part {
    /// Whether it is this one character. A star is none.
    fn is(&self, c: char) -> bool {
        match self {
            Self::Star => false,
            Self::One(one) => *one == c,
            Self::Set { not, ranges } => {
                ranges.iter().any(|(from, to)| (*from..=*to).contains(&c)) != *not
            }
        }
    }
}

/// A pattern of `*`, `?`, `[…]` and `[!…]`. A dot at the start of a name is a character as any other.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Pattern(Vec<Part>);

impl Pattern {
    pub fn new(pattern: &str) -> Self {
        let written: Vec<char> = pattern.chars().collect();
        let mut parts = Vec::with_capacity(written.len());
        let mut at = 0;
        while let Some(&c) = written.get(at) {
            at += 1;
            parts.push(match c {
                '*' if parts.last() == Some(&Part::Star) => continue,
                '*' => Part::Star,
                '?' => Part::Set {
                    not: true,
                    ranges: Vec::new(),
                },
                '[' => match set_end(&written, at) {
                    Some(end) => {
                        let read = set(&written[at..end]);
                        at = end + 1;
                        read
                    }
                    None => Part::One('['),
                },
                c => Part::One(c),
            });
        }
        Self(parts)
    }

    /// One that matches without regard to case, for names that were [`folded`].
    pub fn folded(pattern: &str) -> Self {
        Self::new(&folded(pattern))
    }

    pub fn matches(&self, name: &str) -> bool {
        let name: Vec<char> = name.chars().collect();
        let (mut part, mut at) = (0, 0);
        // The last star, and how far it reaches: the only place to try again from.
        let mut star = None;
        while at < name.len() {
            match self.0.get(part) {
                Some(Part::Star) => {
                    part += 1;
                    star = Some((part, at));
                }
                Some(one) if one.is(name[at]) => {
                    part += 1;
                    at += 1;
                }
                _ => {
                    let Some((after, reached)) = &mut star else {
                        return false;
                    };
                    *reached += 1;
                    (part, at) = (*after, *reached);
                }
            }
        }
        self.0[part..].iter().all(|part| *part == Part::Star)
    }
}

/// Where the set that begins at `at` ends. A `]` that comes first belongs to it.
fn set_end(pattern: &[char], at: usize) -> Option<usize> {
    let mut end = at;
    if pattern.get(end) == Some(&'!') {
        end += 1;
    }
    if pattern.get(end) == Some(&']') {
        end += 1;
    }
    let found = pattern.get(end..)?.iter().position(|c| *c == ']')?;
    Some(end + found)
}

/// Reads what stands between `[` and `]`. A range that runs backwards is left out with both its ends,
/// so a set of nothing else has no character in it.
fn set(written: &[char]) -> Part {
    let mut chunks: Vec<Vec<char>> = Vec::new();
    // A `-` that comes first is itself, and after a range so is the next one.
    let (mut from, mut look) = (0, if written[0] == '!' { 2 } else { 1 });
    while let Some(found) = written
        .get(look..)
        .and_then(|rest| rest.iter().position(|c| *c == '-'))
    {
        let dash = look + found;
        chunks.push(written[from..dash].to_vec());
        from = dash + 1;
        look = dash + 3;
    }
    match chunks.last_mut() {
        Some(last) if from == written.len() => last.push('-'),
        _ => chunks.push(written[from..].to_vec()),
    }
    for second in (1..chunks.len()).rev() {
        if chunks[second - 1].last() > chunks[second].first() {
            let rest = chunks.remove(second);
            chunks[second - 1].pop();
            chunks[second - 1].extend_from_slice(&rest[1..]);
        }
    }
    let not = chunks[0].first() == Some(&'!');
    let mut ranges = Vec::new();
    for (index, chunk) in chunks.iter().enumerate() {
        let singles = usize::from(not && index == 0)..chunk.len();
        ranges.extend(chunk[singles].iter().map(|c| (*c, *c)));
        let next = chunks.get(index + 1).and_then(|next| next.first());
        if let (true, 0, 1, Some(to)) = (not, index, chunk.len(), next) {
            // Nothing is left before the `-` but the `!`, which is no start of a range.
            ranges.extend([('-', '-'), (*to, *to)]);
        } else if let (Some(from), Some(to)) = (chunk.last(), next) {
            ranges.push((*from, *to));
        }
    }
    Part::Set { not, ranges }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_text_is_folded_as_each_of_its_letters_is() {
        for (text, fold) in [
            ("", ""),
            ("Heron", "heron"),
            ("Fluß, STRASSE", "fluss, strasse"),
            ("ß", "ss"),
            ("İ I ı", "i\u{307} i ı"),
            ("ΣΊΣΥΦΟΣ ﬁSH", "σίσυφοσ fish"),
        ] {
            assert_eq!(folded(text), fold);
            assert_eq!(folded(text), caseless::default_case_fold_str(text));
        }
    }
}
