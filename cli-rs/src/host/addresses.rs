//! Which web addresses the model may open here (ADR 0009). The server does not know this chat, so
//! it is decided before a request goes out.
use super::*;
use jarvis_outgoing::{Given, refusal, spelled};

/// Where a chat keeps the addresses it was given, each as a digest.
const GIVEN: &str = "given";

/// Whether text of the web is in the chat.
const WEB: &str = "given_web";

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

    /// Remember the addresses in a result. A call that was refused tells of none, and once text of
    /// the web is in the chat, neither does a file, a command or a preview: a page could have the
    /// model write an address there and read it back.
    pub(super) fn learn(&mut self, name: &str, result: &Value) {
        if result["ok"] != true && result["dispatched"] != true {
            return;
        }
        let data = &mut self.session.conv.data;
        if is_web(name) {
            data[WEB] = json!(true);
        } else if !is_work(name) || data[WEB] == true {
            return;
        }
        if let Some(text) = result["text"].as_str() {
            self.gave(text);
        }
    }

    /// The arguments to read a page with, or what the model is told instead.
    pub(super) fn page(&self, args: &Value) -> Result<Value, Value> {
        let mut args = args.clone();
        if let Some(address) = args["url"].as_str() {
            let given = self.given();
            if let Some(text) = refusal(address, &given) {
                return Err(json!({"ok":false,"started":false,"reason":"blocked","text":text}));
            }
            if given.has(address) {
                args["url"] = json!(spelled(address));
            }
        }
        Ok(args)
    }
}
