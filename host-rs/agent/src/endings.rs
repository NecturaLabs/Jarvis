//! What the user hears of a request that ends without the model's own answer (`jarvis/agent/endings.py`).

use std::sync::LazyLock;

use serde_json::Value;

static SAID: LazyLock<Value> = LazyLock::new(|| {
    let replies: Value = serde_json::from_str(jarvis_contracts::REPLIES).expect("they are JSON");
    replies["endings"].clone()
});

/// A sentence of `endings` in `contracts/replies.json`.
pub fn said(name: &str) -> &'static str {
    SAID[name].as_str().unwrap_or_default()
}

/// What stands in the conversation where the user stopped a request. The model never says it.
pub fn mark() -> &'static str {
    said("mark")
}
