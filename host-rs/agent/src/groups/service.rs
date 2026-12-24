//! The tools that only the voice service can do, as it has the speaker, the microphone, what the PC plays
//! and the watches of the screen: its voice, a recording of it, a song, what is heard in PC audio and who
//! may ask there, and the watches.
//!
//! The gate decides here, as about any call. What a call acts on and what it does is asked of the service,
//! which is told whose the request is and what came into it.

use std::time::{Duration, Instant};

use jarvis_gate::Args;
use serde::Deserialize;
use serde_json::{Value, json};

use crate::tool::{Asked, Desk, Done, Facts, Failed, Group, How, OWN};

/// Asks the voice service about a call of a request, by the request's name.
pub type Asks = Box<dyn Fn(&str, Value) -> Value + Send + Sync>;

const TOOLS: [&str; 8] = [
    "set_voice",
    "voice_record",
    "sing",
    "pc_audio_listen",
    "pc_audio_authority",
    "pc_watch",
    "pc_watches",
    "pc_watch_stop",
];

pub struct Service(pub Asks);

#[derive(Deserialize)]
struct Told {
    #[serde(default)]
    failed: Option<Why>,
    #[serde(default)]
    said: Value,
}

#[derive(Deserialize)]
struct Why {
    how: String,
    why: String,
    origin: String,
    note: String,
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct Said {
    text: String,
    origin: String,
    ok: bool,
    spoken: String,
    note: String,
    acted: bool,
    uncertain: bool,
    /// The service plays what the call made.
    sound: bool,
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct Found {
    serious: String,
    unsteered: bool,
    withheld: Vec<String>,
}

impl Service {
    fn ask(&self, step: &str, asked: &Asked<'_>, missing: How) -> Result<Value, Failed> {
        let (moment, request) = (asked.moment, &asked.moment.request);
        let left = moment.until.saturating_duration_since(Instant::now());
        let about = json!({
            "what": "tool",
            "step": step,
            "name": asked.tool.name,
            "args": asked.args,
            "about": {
                "foreign": request.foreign,
                "delegated": request.delegated,
                "scheduled": request.scheduled,
                "noted": request.noted,
                "words": request.owner(),
                "said": &*moment.heard,
                "outside": request.outside,
                "pc_overlap": request.overlap,
                "time_left": left.as_secs_f64(),
            },
        });
        let told = serde_json::from_value((self.0)(&asked.desk.request, about));
        let told: Told =
            told.map_err(|_| Failed::new(missing, "the voice service gave no answer"))?;
        let Some(Why {
            how,
            why,
            origin,
            note,
        }) = told.failed
        else {
            return Ok(told.said);
        };
        let how = match &*how {
            "failed" => How::Failed,
            "refused" => How::Refused,
            "nudged" => How::Nudged,
            "stopped" => How::Stopped,
            "uncertain" => How::Uncertain,
            _ => How::Broken,
        };
        Err(Failed::new(how, why).said_by(&origin, &note))
    }
}

fn read<T: serde::de::DeserializeOwned>(said: Value) -> Result<T, Failed> {
    serde_json::from_value(said).map_err(|_| Failed::new(How::Broken, "an answer without sense"))
}

impl Group for Service {
    fn has(&self, tool: &str) -> bool {
        TOOLS.contains(&tool)
    }

    fn facts(&self, asked: &Asked<'_>) -> Result<Facts, Failed> {
        let found: Found = read(self.ask("facts", asked, How::Failed)?)?;
        Ok(Facts {
            serious: found.serious,
            is_unsteered: found.unsteered,
            withheld: found.withheld,
        })
    }

    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        read(self.ask("prepare", asked, How::Failed)?)
    }

    fn start_of(&self, desk: &Desk, tool: &str, cut: &str) -> Option<Args> {
        let question = json!({"what": "cut_call", "name": tool, "arguments": cut});
        serde_json::from_value((self.0)(&desk.request, question)).ok()
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let missing = if asked.tool.side_effect {
            How::Uncertain
        } else {
            How::Failed
        };
        let said: Said = read(self.ask("run", asked, missing)?)?;
        Ok(Done {
            origin: if said.origin.is_empty() {
                OWN.into()
            } else {
                said.origin
            },
            is_ok: said.ok,
            spoken: said.spoken,
            note: said.note,
            has_acted: said.acted,
            is_uncertain: said.uncertain,
            has_sounded: said.sound,
            waited: Duration::ZERO,
            ..Done::of(said.text)
        })
    }
}
