//! Which addresses may be opened, from the cases Python is held to as well.
use jarvis_contracts::{Json, WEB};
use jarvis_outgoing::{Given, refusal, spelled};
use serde::Deserialize;

const SAID: Json = WEB.at("outgoing").at("said");

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Case {
    address: Vec<String>, // in parts, so that no secret stands in the file
    why: String,
    given: Vec<Vec<String>>,
    read: Vec<Vec<String>>,
    earlier: Vec<String>,
    words: String,
    cleared: bool,
}

#[test]
fn an_address_leaves_as_the_shared_cases_say() {
    let cases = include_str!("../../../contracts/cases/addresses.json");
    let cases: Vec<Case> = serde_json::from_str(cases).unwrap();
    assert!(!cases.is_empty());
    for (at, case) in cases.into_iter().enumerate() {
        let mut given = Given::default();
        for address in &case.given {
            given.add(&address.concat());
        }
        for text in &case.read {
            given.read(&text.concat());
        }
        given.read(&case.earlier.concat());
        if case.cleared {
            given = Given::default();
        }
        given.read(&case.words);
        // A chat keeps them as this list, and takes them back from it.
        let given = Given::restored(given.newest());
        let asked = case.address.concat();
        let why = (!case.why.is_empty()).then(|| SAID.at(&case.why).words());
        let expected = why.map(|why| SAID.at("opened").words().replace("{why}", why));
        assert_eq!(refusal(&asked, &given), expected, "{at}: {asked:?}");
    }
}

#[test]
fn a_given_address_has_one_spelling() {
    for (written, sent) in [
        (
            "https://BIRDS.example:443/a/b//?x=~",
            "https://birds.example/a/b/?x=~",
        ),
        (
            "https://birds.example/%72ep%6frt/?a=%2f",
            "https://birds.example/report/?a=%2F",
        ),
        ("https://birds.example", "https://birds.example/"),
        ("https://birds.example/a#b", "https://birds.example/a#b"),
        (
            "https://me@birds.example/%72",
            "https://me@birds.example/%72",
        ),
        // Not to be told apart, so nothing opens it. It stays as it is.
        ("http://127.0.0.1:80\u{2100}", "http://127.0.0.1:80\u{2100}"),
    ] {
        assert_eq!(spelled(written), sent);
    }
}

#[test]
fn only_the_newest_addresses_are_kept_and_nothing_else_is_taken_back() {
    let most = WEB.at("outgoing").at("given").at("kept").whole();
    let mut given = Given::default();
    for n in 0..=most {
        given.add(&format!("https://site.example/{n}"));
    }
    assert!(!given.has("https://site.example/0"));
    assert!(given.has("https://site.example/1"));
    given.add("https://site.example/1");
    given.add("https://site.example/new");
    // The one that was given again is not the oldest any more.
    assert!(given.has("https://site.example/1") && !given.has("https://site.example/2"));
    assert_eq!(given.newest().len(), most);
    let again = Given::restored(given.newest());
    assert_eq!(again.newest(), given.newest());
    let long: Vec<_> = (0..=most).map(|n| format!("{n:032x}")).collect();
    let cut = Given::restored(long.iter().map(String::as_str));
    assert_eq!(cut.newest(), long[1..]);
    let other = ["", "https://site.example/1", "ABCDEF", "é", &"g".repeat(32)];
    assert!(Given::restored(other).newest().is_empty());
}

#[test]
fn a_long_address_or_one_beyond_the_text_that_is_read_is_not_given() {
    let limits = WEB.at("outgoing").at("given");
    let address = |length: usize| {
        let start = "https://site.example/";
        format!("{start}{}", "é".repeat(length - start.len()))
    };
    let longest = limits.at("characters").whole();
    let mut given = Given::default();
    given.read(&format!("{} {}", address(longest), address(longest + 1)));
    assert!(given.has(&address(longest)) && !given.has(&address(longest + 1)));
    let text = limits.at("text").whole();
    given.read(&format!("{} https://late.example/a", "é".repeat(text)));
    assert!(!given.has("https://late.example/a"));
}
