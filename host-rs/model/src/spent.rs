//! What a call to the model costs.

use std::ops::AddAssign;

use serde::Deserialize;
use serde_json::Value;

/// The most tokens one call may report: more is a damaged count.
const MOST_TOKENS: i64 = 10_000_000;

/// What one call used, as the model server says it.
#[derive(Clone, Copy, Debug, Default, PartialEq, Deserialize)]
pub struct Spent {
    pub prompt: i64,
    pub completion: i64,
    pub cached: i64,
}

impl AddAssign for Spent {
    fn add_assign(&mut self, more: Self) {
        self.prompt += more.prompt;
        self.completion += more.completion;
        self.cached += more.cached;
    }
}

impl Spent {
    /// Reads an OpenAI `usage` object. A count that cannot be is none.
    pub fn read(usage: &Value) -> Self {
        let count = |value: &Value| {
            let count = value.as_i64();
            count.filter(|count| (0..=MOST_TOKENS).contains(count))
        };
        let count = |value: &Value| count(value).unwrap_or_default();
        let prompt = count(&usage["prompt_tokens"]);
        Self {
            prompt,
            completion: count(&usage["completion_tokens"]),
            cached: count(&usage["prompt_tokens_details"]["cached_tokens"]).min(prompt),
        }
    }

    /// The tokens that count against a limit.
    #[expect(clippy::cast_precision_loss, clippy::cast_possible_truncation)]
    pub fn counted(&self, cached_weight: f64) -> i64 {
        let fresh = (self.prompt - self.cached) as f64;
        (fresh + self.cached as f64 * cached_weight + self.completion as f64).ceil() as i64
    }
}
