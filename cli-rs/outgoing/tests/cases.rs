//! What a look-up may carry off this PC, from the cases Python is held to as well
//! (`contracts/cases/outgoing.json` and `contracts/cases/addresses.json`).
use jarvis_contracts::{Json, WEB};
use jarvis_outgoing::{
    Given, Measure, address_arg, opened_refusal, place_refusal, refusal, typed_refusal,
};
use serde::Deserialize;

const SAID: Json = WEB.at("said").at("outgoing");

#[derive(Deserialize)]
struct Search {
    query: Vec<String>, // in parts, so that no secret stands in the file
    why: String,
    outside: bool,
    #[serde(default)]
    place: bool, // of `time_now` and `weather`, not a search
    #[serde(default)]
    mine: Vec<String>,
    #[serde(default)]
    kept: Vec<String>,
    #[serde(default)]
    said: String,
}

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
#[derive(Default)]
struct Address {
    address: Vec<String>,
    typed: Vec<String>,
    why: String,
    outside: bool,
    given: Vec<Vec<String>>,
    read: Vec<Vec<String>>,
    words: String,
    cleared: bool,
    mine: Vec<String>,
    kept: Vec<String>,
}

fn why(kind: &str) -> Option<&'static str> {
    (!kind.is_empty()).then(|| SAID.at(kind).words())
}
fn sentence(name: &str, kind: &str) -> Option<String> {
    why(kind).map(|why| SAID.at(name).words().replace("{why}", why))
}

#[test]
fn a_query_leaves_as_the_shared_cases_say() {
    let cases = include_str!("../../../contracts/cases/outgoing.json");
    let cases: Vec<Search> = serde_json::from_str(cases).unwrap();
    assert!(!cases.is_empty());
    for (at, case) in cases.into_iter().enumerate() {
        let query = case.query.concat();
        if case.place {
            let expected = sentence("place", &case.why);
            assert_eq!(place_refusal(&query, case.outside), expected, "{at}");
            continue;
        }
        let by = Measure {
            outside: case.outside,
            mine: case.mine,
            kept: case.kept,
            said: case.said,
        };
        assert_eq!(refusal(&query, &by), why(&case.why), "{at}: {query:?}");
    }
}

#[test]
fn an_address_leaves_as_the_shared_cases_say() {
    let cases = include_str!("../../../contracts/cases/addresses.json");
    let cases: Vec<Address> = serde_json::from_str(cases).unwrap();
    assert!(!cases.is_empty());
    for (at, case) in cases.into_iter().enumerate() {
        let mut given = Given::default();
        for address in &case.given {
            given.add(&address.concat());
        }
        for text in &case.read {
            given.read(&text.concat());
        }
        if case.cleared {
            given = Given::default();
        }
        given.read(&case.words);
        // A chat keeps them as this list, and takes them back from it.
        let given = Given::restored(given.newest());
        let by = Measure {
            outside: case.outside,
            mine: case.mine,
            kept: case.kept,
            said: case.words,
        };
        let (refused, name, asked) = if case.typed.is_empty() {
            let asked = case.address.concat();
            (opened_refusal(&asked, &given, &by), "opened", asked)
        } else {
            let asked = case.typed.concat();
            (typed_refusal(&asked, &given, &by), "typed", asked)
        };
        assert_eq!(refused, sentence(name, &case.why), "{at}: {asked:?}");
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

#[test]
fn the_tools_that_open_an_address_are_known() {
    assert_eq!(address_arg("web_read"), Some("url"));
    assert_eq!(address_arg("watch_video"), Some("source"));
    assert_eq!(address_arg("web_search"), None);
}
