//! What a look-up may carry off this PC, from the cases Python is held to as well
//! (`contracts/cases/outgoing.json`).

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use jarvis_tools_web::{
    facts::{plain, say},
    outgoing::{Asked, place_refusal, refusal},
};
use serde::Deserialize;

#[derive(Deserialize)]
struct Case {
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

#[test]
fn a_query_leaves_as_the_shared_cases_say() {
    let cases = include_str!("../../../contracts/cases/outgoing.json");
    let cases: Vec<Case> = serde_json::from_str(cases).unwrap();
    assert!(!cases.is_empty());
    for case in cases {
        let asked = Asked {
            query: case.query.concat(),
            outside: case.outside,
            mine: case.mine,
            kept: case.kept,
            said: case.said,
        };
        if case.place {
            let why = (!case.why.is_empty()).then(|| {
                say(
                    "outgoing",
                    "place",
                    &[("why", plain("outgoing", &case.why))],
                )
            });
            assert_eq!(
                place_refusal(&asked.query, asked.outside),
                why,
                "{:?}",
                asked.query
            );
            continue;
        }
        let why = (!case.why.is_empty()).then(|| plain("outgoing", &case.why));
        assert_eq!(refusal(&asked), why, "{:?}", asked.query);
    }
}
