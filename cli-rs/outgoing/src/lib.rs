//! What a look-up may carry off this PC (ADR 0009): a search, a place, and a web address.
//!
//! The model writes them, so text from a page could have it put a secret into one. An address that
//! the conversation gave tells a site only what it knows, so it is opened as it is, and so is one on
//! this PC. `contracts/cases/addresses.json` and `outgoing.json` hold this and `web/outgoing.py` to
//! the same answers.
#![forbid(unsafe_code)]

mod address;
mod alike;
mod cut;
mod given;
pub mod public;
mod search;
pub mod text;
pub mod url;

pub use address::{refusal, without_secrets};
pub use given::{Given, canonical, spelled};
pub use search::{Known, hides, place_refusal, search_refusal, why};

use std::sync::LazyLock;

use jarvis_contracts::{Json, WEB};
use unicode_normalization::UnicodeNormalization as _;
use unicode_properties::{GeneralCategory, UnicodeGeneralCategory as _};

const FACTS: Json = WEB.at("outgoing");
const SAID: Json = FACTS.at("said");

/// Also what NFKC makes of the one that keeps a line together.
const HYPHEN: char = '\u{2010}';

/// What shows nothing though its category does not say so: a blank letter, a variation selector.
static UNSEEN: LazyLock<Vec<(u32, u32)>> = LazyLock::new(|| {
    let spans: [&str; 14] = const { FACTS.at("unseen").list() };
    let code =
        |digits| u32::from_str_radix(digits, 16).expect("a code point in contracts/web.json");
    spans
        .iter()
        .map(|span| span.split_once('-').unwrap_or((span, span)))
        .map(|(first, last)| (code(first), code(last)))
        .collect()
});

fn is_unseen(c: char) -> bool {
    matches!(
        c.general_category(),
        GeneralCategory::Format | GeneralCategory::Control
    ) || UNSEEN
        .iter()
        .any(|&(first, last)| (first..=last).contains(&c.into()))
}

/// `text` as a reader sees it: look-alike forms are made one, so a full-width digit is a digit, and
/// marks on a character are dropped.
///
/// What does not show is dropped in one form and a space in the other: dropped it splits no number,
/// and as a space it glues none to a word. There a run of them and of blanks is one space, however
/// wide. One form comes back where they are the same.
fn shown(text: &str) -> Vec<String> {
    let (mut dropped, mut spaced) = (String::new(), String::new());
    for c in text.nfkc() {
        let is_line = matches!(c, '\t' | '\n' | '\r');
        let unseen = !is_line && is_unseen(c);
        let blank = text::is_space(c);
        if !unseen {
            if matches!(
                c.general_category(),
                GeneralCategory::NonspacingMark | GeneralCategory::EnclosingMark
            ) {
                continue;
            }
            dropped.push(match c {
                HYPHEN => '-',
                _ if blank && !is_line => ' ',
                _ => c,
            });
        }
        if !unseen && !blank {
            spaced.push(if c == HYPHEN { '-' } else { c });
        } else if !spaced.ends_with(' ') {
            spaced.push(' ');
        }
    }
    if dropped == spaced {
        vec![dropped]
    } else {
        vec![dropped, spaced]
    }
}
