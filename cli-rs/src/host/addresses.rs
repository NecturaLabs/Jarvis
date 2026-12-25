//! What the model may search for (ADR 0009). The server
//! does not know this chat, so it is decided before a request goes out.
use super::*;
use jarvis_outgoing::{Known, place_refusal, search_refusal};

/// Whether text of the web is in the chat.
const WEB: &str = "given_web";

/// Whether a turn, or the summary of older ones, read text from outside.
fn remembers_outside(conv: &Conversation) -> bool {
    let marked = |turn: &Value| turn["outside"].as_str().is_some_and(|by| !by.is_empty());
    conv.data["summary_outside"] == true || conv.turns().iter().any(marked)
}

fn refused(why: String) -> Value {
    json!({"ok":false,"started":false,"reason":"blocked","text":why})
}

/// Whether a result of this tool says what a page or a search does.
fn is_web(name: &str) -> bool {
    matches!(
        name,
        "web_search" | "web_read" | "reddit_search" | "reddit_read"
    )
}

impl Client {
    /// Whether text of the web is in the chat. One that was saved before this was kept has some
    /// when a turn or its summary read text from outside.
    pub(super) fn has_web(&mut self) -> bool {
        let conv = &mut self.session.conv;
        if !conv.data[WEB].is_boolean() {
            conv.data[WEB] = json!(remembers_outside(conv));
        }
        conv.data[WEB] == true
    }

    /// Remember that text of the web came into the chat.
    pub(super) fn learn(&mut self, name: &str, result: &Value) {
        if is_web(name) && (result["ok"] == true || result["dispatched"] == true) {
            self.session.conv.data[WEB] = json!(true);
        }
    }

    /// What the model is told instead of a search or a place that may not leave this computer.
    /// `outside` is what this request read. What people in a call say is not the user's either.
    pub(super) fn unsent(&mut self, name: &str, args: &Value, outside: &[String]) -> Option<Value> {
        let word = |key: &str| args[key].as_str().unwrap_or_default();
        let searches = matches!(name, "web_search" | "reddit_search");
        if !searches && name != "weather" {
            return None;
        }
        let outside = self.for_callers || !outside.is_empty() || self.has_outside();
        if !searches {
            return place_refusal(word("place"), outside).map(refused);
        }
        let known = Known {
            outside,
            ..Known::default()
        };
        let query = format!("{} {}", word("query"), word("subreddit"));
        search_refusal(&query, &known).map(refused)
    }

    /// Whether the chat remembers text from outside: a page, a file, a command's output.
    fn has_outside(&mut self) -> bool {
        remembers_outside(&self.session.conv) || self.has_web()
    }
}
