//! What the host's tools send with a search or a place. The rule itself is held to the shared cases
//! in `cli-rs/outgoing`; here is where it applies.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    io,
    net::{IpAddr, SocketAddr},
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
};

use jarvis_contracts::WEB;
use jarvis_tools_web::{
    Session, Web,
    page::Gate,
    wire::{Later, Opened, Secure, Wire},
};
use serde_json::{Value, json};

/// In parts, so that no scanner takes it for a real one.
const KEY: &str = concat!("ghp_", "A8f5F167f44F4964e6C998deE827110c3e57");

/// Counts who would be asked, and reaches nobody.
#[derive(Default)]
struct Nowhere(AtomicUsize);

impl Wire for Nowhere {
    fn resolve<'a>(&'a self, _host: &'a str, _port: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        self.0.fetch_add(1, Ordering::Relaxed);
        Box::pin(async { Err(io::ErrorKind::NotFound.into()) })
    }

    fn open<'a>(
        &'a self,
        _address: SocketAddr,
        _secure: Option<Secure<'a>>,
    ) -> Later<'a, io::Result<Opened>> {
        self.0.fetch_add(1, Ordering::Relaxed);
        Box::pin(async { Err(io::ErrorKind::NotFound.into()) })
    }
}

impl Gate for Nowhere {
    fn may_open<'a>(&'a self, _address: &'a str) -> Later<'a, bool> {
        Box::pin(async { false })
    }
}

fn sentence(kind: &str, why: &str) -> String {
    let said = WEB.at("outgoing").at("said");
    said.at(kind).words().replace("{why}", said.at(why).words())
}

/// The answer, and how often the network was asked for something.
async fn call(name: &str, args: Value, setting: &Value) -> (Value, usize) {
    let wire = Arc::new(Nowhere::default());
    let web = Web::new(Arc::clone(&wire) as Arc<dyn Wire>, "/nonexistent");
    let said = web
        .call(
            &Session::default(),
            name,
            args,
            setting,
            &Nowhere::default(),
        )
        .await
        .unwrap();
    (said, wire.0.load(Ordering::Relaxed))
}

fn setting() -> Value {
    json!({
        "now": 1_800_000_000_000_000_i64,
        "ahead": 0,
        "twelve_hour": false,
        "home": {"place": "", "point": null},
        "temperature_unit": "celsius",
        "wind_unit": "kmh",
        "outside": false,
    })
}

#[tokio::test]
async fn a_search_with_a_secret_in_it_is_not_sent() {
    for name in ["find_pages", "find_pictures"] {
        for (query, site, sent) in [
            (KEY, "", false),
            ("news", KEY, false),
            ("news", "site.example", true),
        ] {
            let args = json!({
                "service": "http://127.0.0.1:9",
                "query": query,
                "site": site,
                "limit": 3,
            });
            let (said, asked) = call(name, args, &Value::Null).await;
            assert_eq!(said["ok"], false);
            assert_eq!(asked > 0, sent, "{name} {said}");
            assert_eq!(
                said["text"] == sentence("search", "secret"),
                !sent,
                "{said}"
            );
            if !sent {
                // As any search that failed, for a caller that knows no refusals.
                assert_eq!(said["origin"], "tool");
                assert_eq!(said.get("engines"), Some(&Value::Null));
            }
        }
    }
}

#[tokio::test]
async fn a_place_with_a_secret_in_it_is_not_looked_up() {
    for name in ["time_now", "weather"] {
        let (said, asked) = call(name, json!({"place": KEY}), &setting()).await;
        assert_eq!(said["text"], sentence("place", "secret"), "{name}");
        assert_eq!(said["refused"], true, "{name}");
        assert_eq!(asked, 0, "{name}");
    }
}

/// A caller that does not say whether text from outside is there may not be taken to say no.
#[tokio::test]
async fn a_place_counts_as_after_outside_text_unless_the_caller_says_it_is_not() {
    for name in ["time_now", "weather"] {
        for outside in [
            None,
            Some(Value::Null),
            Some(json!("false")),
            Some(json!(true)),
            Some(json!(false)),
        ] {
            let mut setting = setting();
            setting.as_object_mut().unwrap().remove("outside");
            if let Some(outside) = &outside {
                setting["outside"] = outside.clone();
            }
            let args = json!({"place": "someone@mail.example"});
            let (said, _) = call(name, args, &setting).await;
            let is_refused = said["text"] == sentence("place", "email");
            assert_eq!(is_refused, outside != Some(json!(false)), "{name} {said}");
        }
    }
}
