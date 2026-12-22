//! Text of other programs, as it may be shown.

use jarvis_tools_web::text::{is_space, one_line};
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

/// `str.isprintable`, for one character.
fn is_printable(c: char) -> bool {
    c == ' '
        || !matches!(
            c.general_category_group(),
            GeneralCategoryGroup::Other | GeneralCategoryGroup::Separator
        )
}

/// One line without control characters, cut to `limit` characters.
pub fn printable(text: &str, limit: usize) -> String {
    let blank = |c| if is_printable(c) { c } else { ' ' };
    let clean = one_line(&text.chars().map(blank).collect::<String>());
    if clean.chars().count() <= limit {
        return clean;
    }
    let kept: String = clean.chars().take(limit - 1).collect();
    kept + "…"
}

/// `str.strip`.
pub fn strip(text: &str) -> &str {
    text.trim_matches(is_space)
}

/// `str.casefold`.
pub fn folded(text: &str) -> String {
    caseless::default_case_fold_str(text)
}
