//! What a request may use, as the settings say for its channel and mode.

use std::time::Duration;

use jarvis_contracts::EFFORTS; // least first, each with its label
use jarvis_tools_memory::recall_limit;
use serde_json::{Map, Value};

/// The steps and calls of a thorough request that only its time ends.
const UNBOUNDED: u64 = 1_000_000;

/// How hard the model thinks, and in how many tokens at most.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Thinking {
    pub effort: &'static str,
    pub tokens: u64,
}

/// The limits of one channel in one mode.
#[derive(Clone, Debug, PartialEq)]
pub struct Limits {
    pub max_steps: u64,
    pub max_tool_calls: u64,
    pub max_seconds: f64,
    pub reply_tokens: u64,
    pub tool_text_chars: usize,
    /// None: all that the window leaves.
    pub memory_tokens: Option<u64>,
    pub memory_idle_s: f64,
    pub context_tokens: u64,
    /// Whether a remembered request keeps its calls and what they brought.
    pub keeps_work: bool,
    pub thinking: Option<Thinking>,
    /// The efforts the model may raise its own to, least first.
    pub raised: Vec<Thinking>,
    /// Whether the tools are offered by group.
    pub is_routed: bool,
    /// None is written as 0: no limit.
    pub max_lookups: u64,
    pub thorough_lookups: u64,
    pub thorough_seconds: f64,
    /// How long a request waits for what long-term memory holds on it.
    pub recall: Duration,
}

/// Where an effort is among Jarvis's, 0 for one that is none.
fn rank(effort: &Value) -> usize {
    let at = EFFORTS.iter().position(|(known, _)| effort == known);
    at.unwrap_or_default()
}

/// The tokens of an effort. The setting of the least effort is never above that of the most, and one
/// that a request begins with never thinks less than any below it.
fn budget(section: &Map<String, Value>, effort: usize) -> u64 {
    let count = |name: &str| section[name].as_u64().unwrap_or_default();
    let (low, high) = (count("thinking_tokens"), count("thinking_raised_tokens"));
    let (low, high) = match rank(&section["thinking"]) {
        0 => (low.min(high), high),
        _ => (low, high.max(low)),
    };
    match EFFORTS[effort].0 {
        "none" => 0,
        "low" => low,
        "high" => high,
        _ => u64::midpoint(low, high),
    }
}

impl Limits {
    /// Of a section of the settings (`[agent]` or `[chat]`) as its mode has it.
    pub fn of(section: &Map<String, Value>, context_tokens: u64) -> Self {
        let count = |name: &str| section[name].as_u64().unwrap_or_default();
        let seconds = |name: &str| section[name].as_f64().unwrap_or_default();
        let level = |effort: usize| Thinking {
            effort: EFFORTS[effort].0,
            tokens: budget(section, effort),
        };
        let (starts, most) = (rank(&section["thinking"]), rank(&section["thinking_max"]));
        let (lookups, thorough) = (count("max_lookups"), count("thorough_lookups"));
        Self {
            max_steps: count("max_steps"),
            max_tool_calls: count("max_tool_calls"),
            max_seconds: seconds("max_seconds"),
            reply_tokens: count("reply_tokens"),
            tool_text_chars: usize::try_from(count("tool_text_chars")).unwrap_or(usize::MAX),
            memory_tokens: section["memory_tokens"].as_u64(),
            memory_idle_s: seconds("memory_idle_s"),
            context_tokens,
            keeps_work: section["memory_detail"] == "full",
            thinking: (starts > 0).then(|| level(starts)),
            raised: (starts + 1..=most).map(level).collect(),
            is_routed: section["tools"] == "routed",
            max_lookups: lookups,
            thorough_lookups: match (lookups, thorough) {
                (0, _) | (_, 0) => 0,
                _ => thorough.max(lookups),
            },
            thorough_seconds: seconds("thorough_seconds").max(seconds("max_seconds")),
            recall: recall_limit(),
        }
    }

    /// The steps and the calls that a thorough request gets on top of the others.
    pub fn deeper(&self) -> u64 {
        match (self.thorough_lookups, self.max_lookups) {
            (0, _) if self.thorough_seconds > self.max_seconds => UNBOUNDED,
            (0, _) | (_, 0) => 0,
            (thorough, most) => thorough.saturating_sub(most),
        }
    }

    /// The most that one call of the model writes: its thinking, at any effort, and its reply.
    pub fn answer_tokens(&self) -> u64 {
        let levels = self.thinking.iter().chain(&self.raised);
        self.reply_tokens + levels.map(|level| level.tokens).max().unwrap_or_default()
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use serde_json::json;

    use super::*;

    pub(crate) fn limits(changes: &Value) -> Limits {
        let mut section = json!({
            "max_steps": 16, "max_tool_calls": 24, "max_seconds": 90.0, "reply_tokens": 1024,
            "tool_text_chars": 3000, "memory_tokens": 12000, "memory_idle_s": 900.0,
            "memory_detail": "full", "thinking": "none", "thinking_max": "high",
            "thinking_tokens": 192, "thinking_raised_tokens": 768, "tools": "all",
            "max_lookups": 5, "thorough_lookups": 15, "thorough_seconds": 300.0,
        });
        for (name, value) in changes.as_object().unwrap() {
            section[name] = value.clone();
        }
        Limits::of(section.as_object().unwrap(), 49_152)
    }

    #[test]
    fn an_effort_thinks_no_less_than_the_one_below_it() {
        let tokens = |limits: &Limits| -> Vec<u64> {
            let levels = limits.thinking.iter().chain(&limits.raised);
            levels.map(|level| level.tokens).collect()
        };
        assert_eq!(tokens(&limits(&json!({}))), [192, 480, 768]);
        // Raised from nothing, the least one is held to the most. Set as the start, it holds.
        let odd = json!({"thinking_tokens": 900});
        assert_eq!(tokens(&limits(&odd)), [768, 768, 768]);
        let set = json!({"thinking_tokens": 900, "thinking": "low"});
        assert_eq!(tokens(&limits(&set)), [900, 900, 900]);
        assert_eq!(limits(&set).answer_tokens(), 1924);
    }

    #[test]
    fn a_thorough_request_gets_more_but_never_less() {
        assert_eq!(limits(&json!({})).deeper(), 10);
        let fewer = limits(&json!({"thorough_lookups": 2, "thorough_seconds": 10.0}));
        assert_eq!((fewer.deeper(), fewer.thorough_seconds), (0, 90.0));
        assert_eq!(limits(&json!({"max_lookups": 0})).deeper(), UNBOUNDED);
        let no_time = json!({"max_lookups": 0, "thorough_seconds": 90.0});
        assert_eq!(limits(&no_time).deeper(), 0);
    }
}
