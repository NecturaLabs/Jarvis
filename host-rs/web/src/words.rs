//! Words as Python reads them, for what both servers must read alike.

use jarvis_contracts::Json;
use regex_lite::Regex;
use serde::Deserialize;

/// What both servers tell people about their accounts.
pub const TEXTS: Json = jarvis_contracts::TEXTS.at("accounts");

/// Drops the white space around `words`: Python counts four control characters more than Rust.
pub fn strip(words: &str) -> &str {
    words.trim_matches(is_space)
}

/// The parts between white space.
pub fn split(words: &str) -> impl Iterator<Item = &str> {
    words.split(is_space).filter(|part| !part.is_empty())
}

fn is_space(letter: char) -> bool {
    letter.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&letter)
}

pub fn lower(words: &str) -> String {
    words.to_lowercase()
}

/// The accounts that can be named, by the patterns in `contracts/patterns.json`.
pub struct Patterns {
    email: Regex,
    discord: Regex,
}

/// The patterns as they are in that file, for a whole text each.
#[derive(Deserialize)]
pub struct Written {
    email: String,
    discord_id: String,
}

impl TryFrom<Written> for Patterns {
    type Error = regex_lite::Error;

    fn try_from(written: Written) -> Result<Self, Self::Error> {
        let whole = |pattern: &str| Regex::new(&format!(r"\A(?:{pattern})\z"));
        Ok(Self {
            email: whole(&written.email)?,
            discord: whole(&written.discord_id)?,
        })
    }
}

impl Patterns {
    /// An email address as it is kept, or `None` when it is none.
    pub fn email(&self, typed: &str) -> Option<String> {
        const LONGEST: usize = jarvis_contracts::LIMITS
            .at("account")
            .at("email_characters")
            .whole();
        let address = lower(strip(typed));
        let fits = address.chars().count() <= LONGEST && self.email.is_match(&address);
        fits.then_some(address)
    }

    pub fn is_discord(&self, typed: &str) -> bool {
        self.discord.is_match(typed)
    }
}

#[cfg(test)]
pub mod tests {
    use super::*;

    pub fn patterns() -> Patterns {
        let written = include_str!("../../../contracts/patterns.json");
        let written: Written = serde_json::from_str(written).unwrap();
        written.try_into().unwrap()
    }

    #[test]
    fn an_account_is_read_whole_or_not_at_all() {
        let patterns = patterns();
        assert_eq!(patterns.email(" A.b+c@X.Test\n").unwrap(), "a.b+c@x.test");
        for typed in [
            "",
            "a@b",
            "a@b.test x",
            "x\na@b.test",
            "é@b.test",
            "a@b.test.",
        ] {
            assert_eq!(patterns.email(typed), None, "{typed:?}");
        }
        assert_eq!(patterns.email(&format!("{}@b.test", "a".repeat(250))), None);
        assert!(patterns.is_discord("0123"));
        for typed in ["", "12 ", "1\n", "١٢", &"1".repeat(33)] {
            assert!(!patterns.is_discord(typed), "{typed:?}");
        }
    }

    #[test]
    fn white_space_is_what_python_takes_for_it() {
        assert_eq!(strip("\u{1c}\u{85} a b\u{a0}\n"), "a b");
        assert_eq!(
            split(" a\u{1f}b \u{3000} c").collect::<Vec<_>>(),
            ["a", "b", "c"]
        );
    }
}
