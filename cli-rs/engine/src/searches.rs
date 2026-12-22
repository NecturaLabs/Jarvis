//! How often a failing search may be tried again.

/// Counts consecutive failures in one user request, including searches made by page reads.
#[derive(Default, serde::Serialize, serde::Deserialize)]
pub struct SearchLimits {
    web: u8,
    reddit: u8,
}

impl SearchLimits {
    pub fn exhausted(&self, name: &str) -> bool {
        match name {
            "web_search" => self.web >= 3,
            "reddit_search" => self.reddit >= 3,
            _ => false,
        }
    }

    /// Record only dispatched searches. An empty result is still a successful lookup.
    pub fn record(&mut self, name: &str, success: bool) {
        let count = match name {
            "web_search" => &mut self.web,
            "reddit_search" => &mut self.reddit,
            _ => return,
        };
        *count = if success { 0 } else { count.saturating_add(1) };
    }
}
