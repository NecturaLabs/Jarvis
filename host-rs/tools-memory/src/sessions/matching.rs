//! Words found as Python's `re` finds them with `IGNORECASE`.

/// The one lower-case letter of a letter, as in Unicode's list of single ones.
fn lower(letter: char) -> char {
    letter.to_lowercase().next().unwrap_or(letter)
}

/// Whether one letter is the other in some case. Two with one upper case are, as `s` and `ſ`.
fn is_same(wanted: char, letter: char) -> bool {
    let (wanted, letter) = (lower(wanted), lower(letter));
    wanted == letter || wanted.to_uppercase().eq(letter.to_uppercase())
}

/// How many letters stand before the first place with this word in it, in any case.
pub fn find(text: &[char], word: &str) -> Option<usize> {
    let word: Vec<char> = word.chars().collect();
    let is_here = |here: &[char]| {
        word.iter()
            .zip(here)
            .all(|(one, other)| is_same(*one, *other))
    };
    text.windows(word.len().max(1)).position(is_here)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Each as `re.search(re.escape(word), text, re.IGNORECASE)` finds it.
    #[test]
    fn letters_are_found_in_every_case_they_have() {
        for (text, word, at) in [
            ("a Heron", "hERON", Some(2)),
            ("a ẞ or ß", "ß", Some(2)),
            ("STRASSE", "straße", None),
            ("ſpaß", "SPAß", Some(0)),
            ("ᾼ", "ᾳ", Some(0)),
            ("İ", "i", Some(0)),
            ("ı", "i", Some(0)),
            ("ΣΊΣΥΦΟΣ", "σίσυφος", Some(0)),
            ("µ", "Μ", Some(0)),
            ("e\u{301}", "é", None),
            ("", "a", None),
            ("he", "her", None),
        ] {
            let text: Vec<char> = text.chars().collect();
            assert_eq!(find(&text, word), at, "{word}");
        }
    }
}
