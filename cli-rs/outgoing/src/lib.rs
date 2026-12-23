//! What a search or a web address may not carry off this PC (ADR 0009).
//!
//! The model writes both, so text from a page could have it put something private there. A secret is
//! always refused. Once text from outside is in the request or the conversation it remembers, so are
//! e-mail addresses, phone numbers, the addresses of this PC and its networks, the user's own
//! details, and a kept memory word for word. An address that the user, a search or a page gave tells
//! a site only what it knows, so it is opened as it is.
//!
//! The content is checked, never how it was asked. `contracts/cases/outgoing.json` and
//! `contracts/cases/addresses.json` hold this and `web/outgoing.py` to the same answers.
#![forbid(unsafe_code)]

mod address;
mod given;
pub mod net;
mod private;
pub mod text;
pub mod url;

pub use address::{address_arg, opened_refusal, typed_refusal};
pub use given::Given;

use std::sync::LazyLock;

use jarvis_contracts::{Json, WEB};
use unicode_normalization::UnicodeNormalization as _;
use unicode_properties::{GeneralCategory, UnicodeGeneralCategory as _};

const FACTS: Json = WEB.at("outgoing");
const SAID: Json = WEB.at("said").at("outgoing");

/// What a text that leaves is measured by.
#[derive(Clone, Debug, Default)]
pub struct Measure {
    /// Whether text from outside is in the request or the conversation it remembers.
    pub outside: bool,
    /// The user's own details as they set them.
    pub mine: Vec<String>,
    /// Memories that bear on the text.
    pub kept: Vec<String>,
    /// The user's own words of the request.
    pub said: String,
}

/// Why a query may not be sent to the search engines. The words name the kind of text, never the
/// text.
pub fn refusal(query: &str, by: &Measure) -> Option<&'static str> {
    let forms = shown(query);
    if forms
        .iter()
        .any(|form| jarvis_secrets::held(form).is_some())
    {
        return Some(why("secret"));
    }
    let kind = by.outside.then(|| private::private(&forms, &forms, by));
    kind.flatten().map(why)
}

/// Why the service that knows where places are may not be asked for `place`. The user's own details
/// and memories do not count: the town they live in stands in both.
pub fn place_refusal(place: &str, outside: bool) -> Option<String> {
    let by = Measure {
        outside,
        ..Measure::default()
    };
    let why = refusal(place, &by)?;
    Some(const { SAID.at("place").words() }.replace("{why}", why))
}

fn why(kind: &str) -> &'static str {
    match kind {
        "secret" => const { SAID.at("secret").words() },
        "email" => const { SAID.at("email").words() },
        "address" => const { SAID.at("address").words() },
        "phone" => const { SAID.at("phone").words() },
        "detail" => const { SAID.at("detail").words() },
        _ => const { SAID.at("quote").words() },
    }
}

/// What shows nothing though its category does not say so: a blank letter, a variation selector.
static UNSEEN: LazyLock<Vec<(u32, u32)>> = LazyLock::new(|| {
    let spans: [&str; 11] = const { FACTS.at("unseen").list() };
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

/// `text` as a reader sees it: look-alike forms are made one, so a full-width digit is a digit.
///
/// What does not show is dropped in one form and a space in the other: dropped it splits no number,
/// and as a space it glues none to a word. One form comes back where they are the same.
fn shown(text: &str) -> Vec<String> {
    let (mut dropped, mut spaced) = (String::new(), String::new());
    for c in text.nfkc() {
        let seen = match c {
            '\t' | '\n' | '\r' => c,
            _ if is_unseen(c) => {
                spaced.push(' ');
                continue;
            }
            _ if text::is_space(c) => ' ',
            _ => c,
        };
        dropped.push(seen);
        spaced.push(seen);
    }
    if dropped == spaced {
        vec![dropped]
    } else {
        vec![dropped, spaced]
    }
}
