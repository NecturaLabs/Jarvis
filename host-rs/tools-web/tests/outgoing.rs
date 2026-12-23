//! What a look-up may carry off this PC, from the cases Python is held to as well
//! (`contracts/cases/outgoing.json`).

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    io,
    net::{IpAddr, SocketAddr},
    sync::Arc,
};

use jarvis_tools_web::{
    Session, Web,
    facts::{plain, say},
    outgoing::{Asked, place_refusal, refusal},
    page::Gate,
    wire::{Later, Opened, Secure, Wire},
};
use serde::Deserialize;
use serde_json::{Value, json};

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

struct Nowhere;

impl Wire for Nowhere {
    fn resolve<'a>(&'a self, _host: &'a str, _port: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        Box::pin(async { Err(io::ErrorKind::NotFound.into()) })
    }

    fn open<'a>(
        &'a self,
        _address: SocketAddr,
        _secure: Option<Secure<'a>>,
    ) -> Later<'a, io::Result<Opened>> {
        Box::pin(async { Err(io::ErrorKind::NotFound.into()) })
    }
}

impl Gate for Nowhere {
    fn may_open<'a>(&'a self, _address: &'a str) -> Later<'a, bool> {
        Box::pin(async { false })
    }
}

/// A caller that does not say whether text from outside is there may not be taken to say no.
#[tokio::test]
async fn a_place_counts_as_after_outside_text_unless_the_caller_says_it_is_not() {
    let web = Web::new(Arc::new(Nowhere), "/nonexistent");
    let mut setting = json!({
        "now": 1_800_000_000_000_000_i64,
        "ahead": 0,
        "twelve_hour": false,
        "home": {"place": "", "point": null},
        "temperature_unit": "celsius",
        "wind_unit": "kmh",
    });
    for name in ["time_now", "weather"] {
        for outside in [
            None,
            Some(Value::Null),
            Some(json!("false")),
            Some(json!(true)),
            Some(json!(false)),
        ] {
            let is_said_not = outside == Some(json!(false));
            match outside {
                None => _ = setting.as_object_mut().unwrap().remove("outside"),
                Some(outside) => setting["outside"] = outside,
            }
            let args = json!({"place": "someone@mail.example"});
            let session = Session::default();
            let said = web
                .call(&session, name, args, &setting, &Nowhere)
                .await
                .unwrap();
            assert_eq!(
                said["refused"] == true,
                !is_said_not,
                "{name} {setting} {said}"
            );
        }
    }
}
