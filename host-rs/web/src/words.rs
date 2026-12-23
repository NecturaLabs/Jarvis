//! Words as Python reads them, for what both servers must read alike.

pub use jarvis_accounts::words::{Patterns, TEXTS, Written, is_space, lower, strip};
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

/// The parts between white space.
pub fn split(words: &str) -> impl Iterator<Item = &str> {
    words.split(is_space).filter(|part| !part.is_empty())
}

/// `words` on one line, without what cannot be seen: control characters and format marks.
pub fn plain_line(words: &str) -> String {
    let seen = |letter: &char| is_space(*letter) || !(letter.is_control() || is_format(*letter));
    let seen: String = words.chars().filter(seen).collect();
    split(&seen).collect::<Vec<_>>().join(" ")
}

/// Unicode's format marks (Cf).
pub fn is_format(letter: char) -> bool {
    matches!(letter, '\u{ad}' | '\u{600}'..='\u{605}' | '\u{61c}' | '\u{6dd}' | '\u{70f}' | '\u{890}'..='\u{891}' | '\u{8e2}' | '\u{180e}' | '\u{200b}'..='\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2060}'..='\u{2064}' | '\u{2066}'..='\u{206f}' | '\u{feff}' | '\u{fff9}'..='\u{fffb}' | '\u{110bd}' | '\u{110cd}' | '\u{13430}'..='\u{1343f}' | '\u{1bca0}'..='\u{1bca3}' | '\u{1d173}'..='\u{1d17a}' | '\u{e0001}' | '\u{e0020}'..='\u{e007f}')
}

/// Whether Python shows it as it is.
#[cfg_attr(
    not(test),
    expect(dead_code, reason = "for the engine, which nothing calls yet")
)]
pub fn is_printable(letter: char) -> bool {
    use GeneralCategoryGroup::{Other, Separator};
    letter == ' ' || !matches!(letter.general_category_group(), Other | Separator)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn white_space_is_what_python_takes_for_it() {
        assert_eq!(strip("\u{1c}\u{85} a b\u{a0}\n"), "a b");
        assert_eq!(
            split(" a\u{1f}b \u{3000} c").collect::<Vec<_>>(),
            ["a", "b", "c"]
        );
    }
}
