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

/// How many letters stand before the first place with this word in it, in any case. It looks at each
/// letter of the text about once, however much of the word fits in however many places.
pub fn find(text: &[char], word: &str) -> Option<usize> {
    let word: Vec<char> = word.chars().collect();
    if word.is_empty() {
        return Some(0);
    }
    // How much of the word still fits when `fit` letters of it did and the next one is another.
    let step = |shorter: &[usize], mut fit: usize, letter: char| {
        while fit > 0 && !is_same(word[fit], letter) {
            fit = shorter[fit - 1];
        }
        fit + usize::from(is_same(word[fit], letter))
    };
    // For each start of the word, the longest shorter one that it ends with.
    let mut shorter = vec![0; word.len()];
    for at in 1..word.len() {
        shorter[at] = step(&shorter, shorter[at - 1], word[at]);
    }
    let mut fit = 0;
    let end = text.iter().position(|letter| {
        fit = step(&shorter, fit, *letter);
        fit == word.len()
    })?;
    Some(end + 1 - word.len())
}

#[cfg(test)]
mod tests {
    use std::time::{Duration, Instant};

    use super::*;

    #[test]
    fn a_word_that_nearly_fits_everywhere_is_found_in_time() {
        let mut text = vec!['a'; 5_000_000];
        text.push('b');
        let began = Instant::now();
        assert_eq!(find(&text, &("A".repeat(199) + "B")), Some(5_000_000 - 199));
        assert!(began.elapsed() < Duration::from_secs(15));
    }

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
            ("ababAbac", "abac", Some(4)),
            ("aabaabaaab", "AABAAA", Some(3)),
        ] {
            let text: Vec<char> = text.chars().collect();
            assert_eq!(find(&text, word), at, "{word}");
        }
    }
}
