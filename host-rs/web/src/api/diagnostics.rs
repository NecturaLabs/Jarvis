//! What the page's Diagnostics say: which services work now, and what this PC is.
//!
//! Testers read this too, so a service is a fixed name and one word: never an address, a model, a version
//! of anything but Jarvis, or what an error said. As `webchat/services.py`, and nothing beyond it.

use std::{
    sync::{Arc, Mutex, PoisonError},
    time::{Duration, Instant},
};

use http::StatusCode;
use jarvis_tools_web::{
    client::{Client, Manner, Reach},
    service,
    wire::System,
};
use rustls::RootCertStore;
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::{runtime::Handle, time::timeout};

use super::{Answer, Api, Asked, Said};
use crate::{hardware::Hardware, link::Question, store::access::Identity};

/// How often the services that run apart from this one are asked, at most.
const FRESH: Duration = Duration::from_secs(15);
/// How long the search service has for its answer.
const PATIENCE: Duration = Duration::from_secs(1);

/// The search service, "" when searching is switched off: it is not listed then.
#[derive(Deserialize)]
pub struct Told {
    pub search: String,
}

pub struct Diagnostics {
    search: String,
    client: Client,
    elsewhere: Mutex<Option<(Instant, Elsewhere)>>,
    hardware: Hardware,
}

/// What was heard of the services apart from this one.
#[derive(Clone)]
struct Elsewhere {
    search: Option<&'static str>,
    hearing: Value,
}

fn state(works: bool) -> &'static str {
    if works { "available" } else { "unavailable" }
}

impl Diagnostics {
    pub fn new(told: Told, roots: RootCertStore) -> Result<Self, rustls::Error> {
        Ok(Self {
            client: Client::new(Arc::new(System::new(roots)?), "/proc/net"),
            search: told.search,
            elsewhere: Mutex::default(),
            hardware: Hardware::default(),
        })
    }

    /// Whether the search service is up. It searches nothing.
    fn searches(&self) -> Option<&'static str> {
        if self.search.is_empty() {
            return None;
        }
        let address = format!("{}/healthz", self.search.trim_end_matches('/'));
        let asked = async {
            let manner = Manner {
                reach: Reach::ThisPc,
                connect: PATIENCE,
                silence: PATIENCE,
            };
            let said = service::ask(&self.client, &address, &[], manner, 4096).await;
            said.is_ok_and(|said| said.status == StatusCode::OK)
        };
        let is_up = Handle::current().block_on(async { timeout(PATIENCE, asked).await });
        Some(state(is_up.unwrap_or(false)))
    }
}

impl Api {
    pub(super) fn diagnostics(&self, _: &Asked<'_>, _: &Identity) -> Answer {
        let about = &self.diagnostics;
        let status = self.status()?;
        // Held while they are asked, so that many who come at once ask once.
        let mut kept = about
            .elsewhere
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        let fresh = kept.take().filter(|(at, _)| at.elapsed() < FRESH);
        let can = self.ask(Question::Abilities {
            profile: None,
            opens: false,
        })?;
        let speech = self.speech.as_deref();
        let asks = Handle::current();
        let (at, elsewhere) = fresh.unwrap_or_else(|| {
            let elsewhere = Elsewhere {
                search: about.searches(),
                hearing: speech.map_or(Value::Null, |speech| {
                    state(asks.block_on(speech.hears())).into()
                }),
            };
            (Instant::now(), elsewhere)
        });
        *kept = Some((at, elsewhere.clone()));
        drop(kept);

        let mut services = vec![("web", json!("available"))];
        services.push(("model", model(&status).into()));
        if let Some(search) = elsewhere.search {
            services.push(("search", search.into()));
        }
        if let Some(speech) = speech {
            services.push(("hearing", elsewhere.hearing));
            let speaks = asks.block_on(speech.can_speak());
            services.push(("voice", state(speaks).into()));
            services.push(("wake", state(speech.can_wake()).into()));
        }
        let services: Vec<_> = services
            .into_iter()
            .map(|(id, state)| json!({"id": id, "state": state}))
            .collect();
        Ok(Said::json(
            StatusCode::OK,
            &json!({
                "version": status["version"],
                "services": services,
                "recorded": {
                    "transcripts": true,
                    "speech": speech.is_some(),
                    "images": can["vision"],
                },
                "hardware": about.hardware.now(),
                "terms": self.consent.version,
            }),
        ))
    }
}

/// How the model does. Everyone shares it: with a line for it, or while it loads, replies are slower.
fn model(status: &Value) -> &'static str {
    let (model, line) = (&status["model"], &status["line"]);
    let named = model["state"].as_str().unwrap_or_default();
    if model["reachable"] != true || matches!(named, "failed" | "unloaded") {
        "unavailable"
    } else if named == "loading" || line["waiting"].as_u64().is_some_and(|waiting| waiting > 0) {
        "degraded"
    } else {
        "available"
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_model_is_slower_with_a_line_and_gone_when_it_is_unloaded() {
        let status = |reachable: bool, state: &str, waiting: u64| {
            let status = json!({
                "model": {"reachable": reachable, "state": state}, "line": {"waiting": waiting},
            });
            model(&status)
        };
        assert_eq!(status(true, "ready", 0), "available");
        assert_eq!(status(true, "ready", 1), "degraded");
        assert_eq!(status(true, "loading", 0), "degraded");
        for (reachable, state) in [(false, "ready"), (true, "failed"), (true, "unloaded")] {
            assert_eq!(status(reachable, state, 0), "unavailable");
        }
    }
}
