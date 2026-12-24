//! What the audit log and Jarvis's own log keep of a request (`jarvis/audit.py`, `jarvis/steplog.py`).

use std::path::PathBuf;

use jarvis_contracts::{AUDIT, LOGS};
use jarvis_local::auditlog::{AuditLog, Rules};
use jarvis_program::log::{Event, Level, Outcome};
use jarvis_secrets::{is_plain_name, masked, masked_value};
use serde_json::{Map, Value, json};

/// What stands in the place of a name that the model made up.
const NO_NAME: &str = AUDIT.at("no_name").words();
const REASONS: [&str; 20] = LOGS.at("reasons").list();
/// Steps that a line of their own already tells, with more.
const TOLD: [&str; 2] = ["model_call", "tool_result"];
/// The numbers of a step that the log has.
const NUMBERS: [&str; 24] = [
    "action",
    "after",
    "before",
    "calls",
    "chars",
    "completion_tokens",
    "kept",
    "limit",
    "lookups",
    "made",
    "not_run",
    "ok",
    "outside",
    "part",
    "prompt_tokens",
    "reused_tokens",
    "seconds",
    "started",
    "step",
    "steps",
    "stopped",
    "tokens",
    "turns",
    "window_s",
];

/// The log of one request.
pub struct Audit<'a> {
    /// Jarvis's folder for what it keeps.
    pub state: PathBuf,
    pub rules: Rules,
    /// On every event, such as where the request comes from.
    pub tags: Map<String, Value>,
    /// What Jarvis's own log calls the request. Nothing outside of one.
    pub request: String,
    /// Is given every event as well, with its secrets masked.
    pub hears: Option<&'a (dyn Fn(&Value) + Sync)>,
}

/// What the settings say of the log (`[privacy]`).
pub fn rules(privacy: &Value) -> Rules {
    let days = privacy["keep_days"].as_u64().unwrap_or_default();
    Rules {
        keep_days: u32::try_from(days).unwrap_or(u32::MAX),
        digest: privacy["audit_text"] == "digest",
    }
}

impl Audit<'_> {
    /// Keeps an event. One that cannot be written is told in the log, and the request goes on.
    pub fn record(&self, event: &str, mut fields: Value) {
        if let Some(name) = fields["op"].as_str()
            && !name.is_empty()
            && !is_plain_name(name)
        {
            fields["op"] = NO_NAME.into();
        }
        noted(event, &fields);
        let mut entry = json!({"event": event});
        let tags = self.tags.iter();
        for (name, value) in fields.as_object().into_iter().flatten().chain(tags) {
            entry[name] = value.clone();
        }
        if !self.request.is_empty() {
            entry["request_id"] = (*self.request).into();
        }
        let log = AuditLog {
            state: &self.state,
            rules: self.rules,
        };
        if let Err(error) = log.record(&entry) {
            let words = "The audit log could not be written";
            Event::new(Level::Error, "agent.audit.unwritten", words)
                .error(format_args!("{:?}", error.kind()))
                .code("what", event)
                .write();
        }
        if let Some(hears) = self.hears {
            hears(&masked_value(&entry, &masked));
        }
    }
}

/// Notes a step in Jarvis's own log: its name and its numbers, and nobody's words.
fn noted(event: &str, fields: &Value) {
    let level = if TOLD.contains(&event) {
        Level::Debug
    } else {
        Level::Info
    };
    let known = match event {
        "tool_call" => Some("tool.call.started"),
        "tool_rejected" => Some("tool.call.refused"),
        _ => None,
    };
    let mut line = Event::new(
        level,
        known.unwrap_or("agent.noted"),
        "The agent noted a step",
    );
    for name in NUMBERS {
        line = match &fields[name] {
            Value::Bool(value) => line.flag(name, *value),
            Value::Number(value) => match (value.as_i64(), value.as_f64()) {
                (Some(value), _) => line.whole(name, value),
                (None, Some(value)) => line.part(name, value),
                _ => line,
            },
            _ => line,
        };
    }
    let reason = fields["reason"].as_str().map(|reason| {
        if REASONS.contains(&reason) {
            reason.replace([',', '\''], "").replace(' ', "-")
        } else {
            "other".into()
        }
    });
    let is_made_up = event == "tool_denied" && reason.as_deref() == Some("other");
    if let Some(name) = fields["op"].as_str().filter(|_| !is_made_up) {
        line = line.code("op", name);
    }
    if let Some(verdict) = fields["verdict"].as_str() {
        line = line.code("verdict", verdict);
    }
    if let Some(reason) = reason {
        line = line.code("reason", reason);
    }
    if event == "tool_rejected" {
        line = line.outcome(Outcome::Refused);
    }
    if known.is_none() {
        line = line.code("what", event);
    }
    line.write();
}
