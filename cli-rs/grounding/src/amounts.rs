//! The amounts a text says in digits.

use std::collections::HashSet;

use crate::{Side, plain::split};

/// The most digits an amount has.
const DIGITS: usize = 9;

/// What a digit is worth. Digits of other scripts count in Python: each script has its ten in a row.
pub fn digit(side: Side, c: char) -> Option<i64> {
    if let Some(digit) = c.to_digit(10) {
        return Some(digit.into());
    }
    match side {
        Side::Client => None,
        #[cfg(feature = "host")]
        Side::Host => {
            use unicode_properties::{GeneralCategory, UnicodeGeneralCategory as _};
            let is = |c: char| c.general_category() == GeneralCategory::DecimalNumber;
            if !is(c) {
                return None;
            }
            let before = (0..u32::from(c)).rev().map_while(char::from_u32);
            i64::try_from(before.take_while(|c| is(*c)).count() % 10).ok()
        }
    }
}

/// The amounts that the user said in digits. Without a sign a number is meant either way.
pub fn amounts(side: Side, words: &str) -> HashSet<i64> {
    let mut found = HashSet::new();
    for token in split(side, words) {
        let ends = |c: char| ".,;:!?)(".contains(c);
        if token.contains('/') || token.trim_matches(ends).contains('.') {
            continue; // an address, a version or a decimal is no amount to set
        }
        let bare = token.trim_matches(|c: char| ends(c) || "[]\"'".contains(c));
        let bare = bare.strip_suffix('%').unwrap_or(bare);
        let digits = bare.strip_prefix(['+', '-']).unwrap_or(bare);
        if !(1..=DIGITS).contains(&digits.chars().count()) {
            continue;
        }
        let read = |sum: i64, c: char| Some(sum * 10 + digit(side, c)?);
        let Some(number) = digits.chars().try_fold(0, read) else {
            continue;
        };
        if !bare.starts_with('-') {
            found.insert(number);
        }
        if !bare.starts_with('+') {
            found.insert(-number);
        }
    }
    found
}
