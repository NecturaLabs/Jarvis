//! Which web addresses the model may open here, and what it may search for (ADR 0009). The server
//! does not know this chat, so it is decided before a request goes out.
use super::*;
use jarvis_outgoing::{Given, Known, place_refusal, refusal, search_refusal, spelled};

/// Where a chat keeps the addresses it was given, each as a digest.
const GIVEN: &str = "given";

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

/// Whether it shows what a file, a command or a preview does.
fn is_work(name: &str) -> bool {
    tools::media(name)
        || matches!(
            name,
            "run_command" | "read_file" | "list_files" | "search_files" | "workspace_read"
        )
}

impl Client {
    fn given(&self) -> Given {
        let kept = self.session.conv.data[GIVEN].as_array();
        Given::restored(kept.into_iter().flatten().filter_map(Value::as_str))
    }

    /// Remember the addresses in a text the model did not write.
    pub(super) fn gave(&mut self, text: &str) {
        let mut given = self.given();
        given.read(text);
        self.session.conv.data[GIVEN] = json!(given.newest());
    }

    /// Whether text of the web is in the chat. One that was saved before this was kept has some
    /// when a turn or its summary read text from outside.
    pub(super) fn has_web(&mut self) -> bool {
        let conv = &mut self.session.conv;
        if !conv.data[WEB].is_boolean() {
            conv.data[WEB] = json!(remembers_outside(conv));
        }
        conv.data[WEB] == true
    }

    /// Remember the addresses in a result. Of what the server looked up, the gateway says which
    /// part is not the model's own words. A call that was refused tells of none, and once text of
    /// the web is in the chat, neither does a file, a command or a preview: a page could have the
    /// model write an address there and read it back.
    pub(super) fn learn(&mut self, name: &str, result: &mut Value) {
        let gives = result.as_object_mut().and_then(|all| all.remove("gives"));
        for text in gives.iter().filter_map(Value::as_array).flatten() {
            self.gave(text.as_str().unwrap_or_default());
        }
        let (ok, sent) = (result["ok"] == true, result["dispatched"] == true);
        if is_web(name) && (ok || sent) {
            self.session.conv.data[WEB] = json!(true);
        } else if is_work(name) && (ok || sent && tools::local(name)) && !self.has_web() {
            self.gave(result["text"].as_str().unwrap_or_default());
        }
    }

    /// The arguments to read a page with, or what the model is told instead.
    pub(super) fn page(&self, args: &Value) -> Result<Value, Value> {
        let mut args = args.clone();
        if let Some(address) = args["url"].as_str() {
            let given = self.given();
            if let Some(text) = refusal(address, &given) {
                return Err(refused(text));
            }
            if given.has(address) {
                args["url"] = json!(spelled(address));
            }
        }
        Ok(args)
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
