//! What the user set about how requests run. The program around the engine reads it.
use std::{collections::BTreeSet, time::Duration};

/// Limits and preferences for one request. The program keeps the times within a sane range. The
/// engine corrects the token counts and the percentage where it uses them. The defaults switch no
/// tool off, so a program that cannot read its settings must stop, not fall back on them.
#[derive(Clone, Debug)]
pub struct Settings {
    /// Tools the user switched off.
    pub denied: BTreeSet<String>,
    pub reply_tokens: usize,
    pub thinking_tokens: usize,
    pub thinking_raised_tokens: usize,
    pub temperature: Option<f64>,
    pub request_timeout: Duration,
    pub command_seconds: i64,
    /// An editor's request ends after this long, or this many steps or calls.
    pub max_time: Duration,
    pub max_steps: usize,
    pub max_tool_calls: usize,
    /// The request has to end once this many answers in a row brought no new call that worked.
    pub idle_answers: Option<usize>,
    /// Characters of one result that the model gets.
    pub result_chars: usize,
    /// Look-ups on the web after which only an answer is left. 0 for any number.
    pub max_lookups: usize,
    /// How full the window may be before older work is summarized.
    pub compact_percent: usize,
    /// Tokens of earlier conversation a request carries. Most of the window when not set.
    pub memory_tokens: Option<usize>,
    /// Whether a saved turn keeps its tool calls and results.
    pub keep_work: bool,
    pub show_tests: bool,
    pub day_clock: bool,
    pub number_format: String,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            denied: BTreeSet::new(),
            reply_tokens: 8192,
            thinking_tokens: 1024,
            thinking_raised_tokens: 8192,
            temperature: None,
            request_timeout: Duration::from_secs(600),
            command_seconds: 180,
            max_time: Duration::from_secs(600),
            max_steps: 30,
            max_tool_calls: 40,
            idle_answers: None,
            result_chars: 20000,
            max_lookups: 0,
            compact_percent: 80,
            memory_tokens: None,
            keep_work: true,
            show_tests: true,
            day_clock: false,
            number_format: "comma".into(),
        }
    }
}

impl Settings {
    pub fn denies(&self, tool: &str) -> bool {
        self.denied.contains(tool)
    }

    /// Tokens for the reply, and for thinking at this effort.
    pub fn budget(&self, effort: &str) -> (usize, usize) {
        let reply = self.reply_tokens.clamp(64, 65536);
        let high = self.thinking_raised_tokens.clamp(32, 32768);
        let low = self.thinking_tokens.min(high);
        (
            reply,
            match effort {
                "none" => 0,
                "low" => low,
                "medium" => (low + high) / 2,
                _ => high,
            },
        )
    }
}
