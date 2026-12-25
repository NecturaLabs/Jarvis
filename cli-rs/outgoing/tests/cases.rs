//! What a look-up may carry off this PC, from the cases Python is held to as well.
use jarvis_contracts::{Json, WEB};
use jarvis_outgoing::{
    Given, Known, hides, place_refusal, search_refusal, spelled, why, without_secrets,
};
use serde::Deserialize;
use std::time::{Duration, Instant};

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
fn the_log_shows_an_address_as_the_shared_cases_say() {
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
        let (is_given, is_hidden) = (given.has(&asked), hides(&asked, true));
        let is_here = ["localhost", "127.", "[::1]"]
            .iter()
            .any(|host| asked.to_lowercase().contains(host));
        if case.why.is_empty() {
            assert!(is_given || !is_hidden || is_here, "{at}: {asked:?}");
        } else {
            assert!(is_hidden && !is_given, "{at}: {asked:?}");
        }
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

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Query {
    query: Vec<String>, // in parts, too
    why: String,
    outside: bool,
    place: bool, // of `time_now` and `weather`, not a search
    mine: Vec<String>,
    kept: Vec<String>,
    said: String,
}

#[test]
fn a_query_leaves_as_the_shared_cases_say() {
    let cases = include_str!("../../../contracts/cases/outgoing.json");
    let cases: Vec<Query> = serde_json::from_str(cases).unwrap();
    assert!(!cases.is_empty());
    for (at, case) in cases.into_iter().enumerate() {
        let asked = case.query.concat();
        let known = Known {
            outside: case.outside,
            mine: &case.mine,
            kept: &case.kept,
            said: &case.said,
        };
        let (kind, told) = if case.place {
            ("place", place_refusal(&asked, case.outside))
        } else {
            ("search", search_refusal(&asked, &known))
        };
        let why = (!case.why.is_empty()).then(|| SAID.at(&case.why).words());
        let expected = why.map(|why| SAID.at(kind).words().replace("{why}", why));
        assert_eq!(told, expected, "{at}: {asked:?}");
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Logged {
    text: Vec<String>, // in parts, too
    #[serde(default)]
    address: bool,
    hidden: bool,
    kept: Option<String>, // where it differs
}

#[test]
fn the_audit_log_keeps_what_the_shared_cases_say() {
    let cases = include_str!("../../../contracts/cases/withheld.json");
    let cases: Vec<Logged> = serde_json::from_str(cases).unwrap();
    assert!(!cases.is_empty());
    for case in cases {
        let text = case.text.concat();
        assert_eq!(hides(&text, case.address), case.hidden, "{text:?}");
        assert_eq!(without_secrets(&text, 300), case.kept.unwrap_or(text));
    }
    let long = format!(
        "{} https://a.example/?k={}",
        "é".repeat(299),
        "x".repeat(3000)
    );
    assert!(without_secrets(&long, 300).chars().count() <= 2300);
}

#[test]
fn a_query_too_long_to_be_checked_is_refused() {
    let most = WEB.at("outgoing").at("shown_characters").whole();
    let longest: String = "heron ".chars().cycle().take(most).collect();
    let known = Known {
        outside: true,
        ..Known::default()
    };
    assert_eq!(search_refusal(&longest, &known), None);
    let long = SAID.at("long").words();
    for query in [
        format!("{longest}s"),
        "\u{fdfa}".repeat(most / 10), // a reader sees many letters in each
        "\u{200b}".repeat(most + 1),  // and nothing in these
    ] {
        assert_eq!(why(&query, &Known::default()), Some(long));
        let place = SAID.at("place").words().replace("{why}", long);
        assert_eq!(place_refusal(&query, false), Some(place));
    }
}

/// A percent code in a percent code, in both ways to go on for long, and what is only long as written.
#[test]
fn a_long_address_is_looked_at_in_a_moment() {
    let key = ["A8f5F167f44F4964", "e6C998deE827110c3e57"].concat();
    let started = Instant::now();
    for nested in [
        format!("%{}", "25".repeat(23_000)),
        format!("%2{}%35", "%3".repeat(23_000)),
    ] {
        let address = format!("https://birds.example/?{nested}");
        assert_eq!(without_secrets(&address, 1_000_000), address);
        let secret = format!("{address}67hp_{key}");
        assert!(!without_secrets(&secret, 1_000_000).contains(&key));
    }
    let long = format!("https://birds.example/?{}", "\u{fdfa}".repeat(200_000));
    assert!(without_secrets(&long, 1_000_000).len() < long.len());
    // Without optimizing, on a busy computer, it takes a tenth of that.
    assert!(started.elapsed() < Duration::from_secs(8));
}

#[test]
fn the_longest_query_is_checked_in_a_moment() {
    let most = WEB.at("outgoing").at("shown_characters").whole();
    let known = Known {
        outside: true,
        ..Known::default()
    };
    for part in [
        "1 ",
        "1\u{200b}",
        "4111 1111 1111 1112 ",
        "%25",
        "a:",
        "+1-",
        "((",
        "4;",
        "a=4&",
        "\u{661}",
    ] {
        let query: String = part.chars().cycle().take(most).collect();
        let started = Instant::now();
        search_refusal(&query, &known);
        // Without optimizing, on a busy computer, it takes a tenth of that.
        assert!(started.elapsed() < Duration::from_secs(8), "{part:?}");
    }
}
