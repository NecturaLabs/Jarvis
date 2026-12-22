//! The checks before one tool call, and the call itself.
use super::*;
use crate::given::KEPT;
use regex::Regex;
use std::sync::LazyLock;

/// What a search shows of each page it opens. The page itself can still be read whole.
pub(super) const PAGE_CHARS: usize = 4000;
/// What came with a request besides the user's words, also what was heard in the computer's sound.
static DATA: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?s)(?:<data origin="[a-z_]*">|<heard>)(.*?)(?:</data>|</heard>)"#).unwrap()
});
/// Every text in the arguments of a call.
fn strings(value: &Value, out: &mut Vec<String>) {
    match value {
        Value::String(text) => out.push(text.clone()),
        Value::Array(items) => items.iter().for_each(|item| strings(item, out)),
        Value::Object(fields) => fields.values().for_each(|field| strings(field, out)),
        _ => {}
    }
}
/// One spelling for an address, without its fragment.
pub(super) fn page_address(raw: &str) -> String {
    url::Url::parse(raw.trim())
        .map(|mut parsed| {
            parsed.set_fragment(None);
            parsed.to_string()
        })
        .unwrap_or_else(|_| raw.trim().to_owned())
}

/// Whether a list of files has this path, or one that ends with it.
fn listed(path: &str, paths: &HashSet<String>) -> bool {
    let path = path.trim_end_matches('/');
    paths.contains(path)
        || paths
            .iter()
            .any(|entry| entry.trim_end_matches('/').rsplit('/').next() == Some(path))
}

impl<H: Host> Runtime<H> {
    /// Text the user did not write: what tools returned in this chat, what came with a request, and
    /// answers drawn from it.
    pub(super) fn seen_text(&self, t: &Turn) -> Vec<String> {
        let mut seen = t.results.clone();
        seen.extend_from_slice(&t.outside);
        for turn in self.host.conversation().turns() {
            let request = turn["request"].as_str().unwrap_or_default();
            let parts = DATA.captures_iter(request);
            seen.extend(parts.map(|part| part[1].replace("&lt;", "<").replace("&gt;", ">")));
            let work = turn["work"].as_array().into_iter().flatten();
            seen.extend(
                work.filter(|m| m["role"] == "tool")
                    .filter_map(|m| m["content"].as_str().map(str::to_owned)),
            );
            if turn["outside"].as_str().is_some_and(|s| !s.is_empty()) || turn["pictures"] == true {
                seen.extend(turn["reply"].as_str().map(str::to_owned));
            }
        }
        for summary in [
            &self.host.conversation().data["summary"],
            &json!(t.window.summary),
        ] {
            if self.host.conversation().data["summary_outside"] == true || !t.outside.is_empty() {
                seen.extend(summary.as_str().map(str::to_owned));
            }
        }
        seen
    }
    /// Whether an action has a target the user did not name. Without all the text from outside, that
    /// target may come from there.
    fn unnamed(&self, name: &str, args: &Value) -> bool {
        if tools::document(name) && self.given.defined(name).is_none() {
            let mut all = vec![];
            strings(args, &mut all);
            return self.host.document_allowed(args, &[])
                && !self.host.document_allowed(args, &all);
        }
        let Some(spec) = self
            .given
            .lookup(name)
            .filter(|spec| spec["effect"] == true)
        else {
            return false;
        };
        let mut targets = tools::targets(spec, args).into_iter();
        targets.any(|text| self.not_the_users(text))
    }
    /// Why an action that names nothing to compare is not the user's, once text from outside came in.
    fn unasked(&self, name: &str, args: &Value, t: &Turn) -> Option<&'static str> {
        // Without arguments it only looks, such as at the volume.
        let changes = args.as_object().is_some_and(|args| !args.is_empty());
        if t.overheard && changes && self.given.marked(name, "by_effect") {
            return Some("overheard_effect");
        }
        // A picture can hold such words too.
        if t.outside.is_empty() && !t.pictures {
            return None;
        }
        let before = t.before.iter().filter(|(ran, _)| ran == name);
        let before: Vec<_> = before.map(|(_, args)| args.clone()).collect();
        if let Some(words) = self.given.later(name, args) {
            // It would act on its own later, so a page's order in other words is refused as well.
            let said = before.contains(args) || self.host.mostly_said(words);
            return (!said).then_some("outside_later");
        }
        let bare =
            self.given.marked(name, "by_effect") || t.transcript && self.given.targetless(name);
        (bare && !self.host.said(args, &before)).then_some("outside_effect")
    }
    /// A refusal in the engine's own words.
    fn blocked(&self, text: &str) -> Value {
        json!({"ok":false,"reason":"blocked","text":notes::named(text, &self.abilities.person)})
    }
    /// Whether this has words that the user did not write in this request.
    fn not_the_users(&self, text: &str) -> bool {
        self.host.named_outside(text, &[text.to_owned()])
    }
    pub(super) fn execute(
        &mut self,
        name: &str,
        args: &Value,
        t: &mut Turn,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<Value> {
        if (t.denied || self.host.edit_denied()) && t.blocked_after_denial(name) {
            return Ok(denial("edit_denied"));
        }
        // A batch can still contain calls from before the last failed search.
        if t.searches.exhausted(self.given.kind(name)) {
            return Ok(denial("search_retries_exhausted"));
        }
        if name == "use_tools" {
            t.loaded.extend(
                args["groups"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(|v| v.as_str().map(str::to_owned)),
            );
            return Ok(json!({"ok":true,"text":"Loading tools."}));
        }
        if name == "todo_write" {
            return t.plan(args, ui);
        }
        if name == KEPT && self.given.defined(name).is_none() {
            if t.results_cut && args["action"] != "forget" {
                return Ok(
                    self.blocked("Not saved: this request read more than can be compared. Ask the user to say what to remember in a message of their own."),
                );
            }
            // A page could ask for a note that steers every later chat. Someone who is only heard in the
            // computer's sound changes none, with or without a grant.
            if t.overheard || !t.outside.is_empty() && args["action"] != "forget" {
                return Ok(
                    self.blocked("Not saved: this request read text from outside. Ask the user to say what to remember in a message of their own."),
                );
            }
            // A picture can hold such words, too. Only the user's own are known not to come from it.
            let note = args["note"].as_str().unwrap_or_default();
            if t.pictures && args["action"] != "forget" && self.not_the_users(note) {
                return Ok(
                    self.blocked("Not saved: this request has a picture, and the words in it cannot be compared with the note. Ask the user to say what to remember in a message of their own."),
                );
            }
            // Every later chat reads the notes, so a password or key never goes in one.
            if redacted(note) != note {
                return Ok(self.blocked("Not saved: this looks like a password or key."));
            }
            let seen = self.seen_text(t);
            return Ok(self.host.remember(args, &seen));
        }
        let outside = &t.outside;
        let checked = self.given.marked(name, "checked");
        if t.outside_cut && !checked && self.unnamed(name, args) {
            let mut refused = self.blocked("Not done: this request read more text from outside than can be compared, so it can act only on what the user named. Ask the user to name the target or command in a message of their own.");
            refused["started"] = json!(false);
            refused["reason"] = json!("outside_target");
            return Ok(refused);
        }
        // These names mean something only for the tools of the catalog.
        let known = self.given.defined(name).is_none();
        if known && tools::media(name) {
            if !self.active() || !self.host.allowed() || self.host.commands_blocked() || t.denied {
                return Ok(denial("blocked"));
            }
            if args["path"]
                .as_str()
                .is_some_and(|v| self.host.named_outside(v, outside))
            {
                return Ok(
                    self.blocked("Not opened: this path appears in text from outside, such as a web page. Ask the user which folder to open."),
                );
            }
            let call = Call {
                name,
                args,
                outside,
                reviewed: false,
                automatic: self.automatic(),
                early: false,
            };
            let result = self
                .host
                .execute(call, cancel, &mut |request| ui.approve(request))?;
            if result["reason"] == "denied" {
                t.denied = true;
            }
            return Ok(result);
        }
        if known && tools::document(name) {
            let source = args[if args["path"].is_string() {
                "path"
            } else {
                "output"
            }]
            .as_str()
            .unwrap_or_default();
            let kind = std::path::Path::new(source)
                .extension()
                .and_then(|s| s.to_str())
                .map(str::to_ascii_lowercase);
            const KINDS: [&str; 3] = jarvis_contracts::CHOICES.at("document_type").list();
            if !kind.is_some_and(|kind| KINDS.contains(&kind.as_str())) {
                // A wrong tool, not a refused edit. Say which one does it.
                let mut wrong = denial("invalid");
                wrong["text"] = json!(
                    "Not run: this tool only handles PDF, DOCX and XLSX files. For a text file use write_file, with mode=edit for one change."
                );
                return Ok(wrong);
            }
            if !self.host.document_allowed(args, outside) || !self.active() {
                return Ok(denial("document_blocked"));
            }
            let call = Call {
                name,
                args,
                outside,
                reviewed: false,
                automatic: self.automatic(),
                early: false,
            };
            let result = self
                .host
                .execute(call, cancel, &mut |request| ui.approve(request))?;
            if result["ok"] != true {
                t.denied = true;
            }
            return Ok(result);
        }
        if known && tools::local(name) {
            let reviewed = t.interactive_auto
                && t.edit_requested != Some(intent::Vote::Edit)
                && (name == "write_file"
                    || name == "run_command"
                        && (t.edit_requested.is_some() || self.host.automatic_file_command(args)));
            let call = Call {
                name,
                args,
                outside,
                reviewed,
                automatic: self.automatic(),
                early: false,
            };
            let result = self
                .host
                .execute(call, cancel, &mut |prompt| ui.approve(prompt))?;
            if name == "run_command" && result["ok"] == true && self.active() {
                for output in result["builds"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(Value::as_str)
                {
                    self.host.built(output);
                }
            }
            if self.host.edit_denied()
                || name == "write_file"
                    && result["ok"] != true
                    && matches!(
                        result["reason"].as_str(),
                        Some("denied" | "edit_denied" | "refused")
                    )
            {
                t.denied = true;
            }
            return Ok(result);
        }
        let spec = self
            .given
            .lookup(name)
            .context("Unknown operation")?
            .clone();
        let spec = &spec;
        // A page could ask to put files where anyone can read them.
        if known
            && name == "site_change"
            && (t.overheard || !t.outside.is_empty())
            && matches!(
                args["action"].as_str(),
                Some("publish" | "update" | "public")
            )
        {
            return Ok(
                self.blocked("Not done: this request read text from outside. Ask the user to say which site to publish in a message of their own."),
            );
        }
        if spec["effect"] == true && !checked {
            let mut targets = tools::targets(spec, args).into_iter();
            let path = args["path"].as_str();
            let from_a_list = |text: &str| {
                !(Some(text) == path && listed(text, &t.paths))
                    && self.host.named_outside(text, &t.listings)
            };
            if targets.any(|text| self.host.named_outside(text, outside) || from_a_list(text)) {
                return Ok(denial("outside_target"));
            }
            if let Some(reason) = self.unasked(name, args, t) {
                return Ok(denial(reason));
            }
            let decision=ui.approve(json!({"kind":"remote","op":name,"text":format!("{name}\n{}",serde_json::to_string_pretty(args)?),"args":args,"choices":["deny","once"]}));
            if decision == "once" && self.words_wait(ui) {
                return Ok(steered_first());
            }
            if decision != "once" || !self.active() || cancel.load(Ordering::Acquire) {
                t.denied = true;
                return Ok(denial("denied"));
            }
            if t.outside.is_empty() && !t.pictures {
                t.before.push((name.to_owned(), args.clone()));
            }
        }
        if known
            && name == "web_read"
            && let Some(url) = args["url"].as_str()
        {
            let address = url::Url::parse(url)
                .map(|mut value| {
                    value.set_fragment(None);
                    value.to_string()
                })
                .unwrap_or_else(|_| url.to_owned());
            if t.challenges.contains(&address) {
                return Ok(json!({"ok":false,"started":false,"reason":"challenge",
                    "text":"This page required browser verification. Use a different source."}));
            }
            let result = self.host.read_page(args, cancel, &mut t.searches);
            if result["reason"] == "challenge" {
                t.challenges.insert(address);
            }
            return Ok(result);
        }
        if known && name == "web_search" && args["read"].is_u64() {
            return self.search_and_read(args, t, cancel, ui);
        }
        self.host.execute(
            Call {
                name,
                args,
                outside,
                reviewed: false,
                automatic: self.automatic(),
                early: false,
            },
            cancel,
            &mut |request| ui.approve(request),
        )
    }
    /// A search that also opens its first results, which saves the model a step for each page.
    pub(super) fn search_and_read(
        &mut self,
        args: &Value,
        t: &mut Turn,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<Value> {
        let mut query = args.clone();
        let count = query
            .as_object_mut()
            .and_then(|fields| fields.remove("read"))
            .and_then(|n| n.as_u64())
            .unwrap_or(0) as usize;
        let call = Call {
            name: "web_search",
            args: &query,
            outside: &t.outside,
            reviewed: false,
            automatic: self.automatic(),
            early: false,
        };
        let mut result = self
            .host
            .execute(call, cancel, &mut |request| ui.approve(request))?;
        if result["ok"] != true || self.host.settings().denies("web_read") {
            return Ok(result);
        }
        let mut text = result["text"].as_str().unwrap_or_default().to_owned();
        result["listed"] = json!(shown::listed(&text));
        let words = args["query"].as_str().unwrap_or_default();
        let pages = self.host.read_results(&text, words, count, cancel);
        result["read"] = json!(pages.len());
        for (url, page) in &pages {
            let page: String = page.chars().take(PAGE_CHARS).collect();
            self.host.also_read(&page);
            self.sources.push(redacted(&page));
            self.places
                .push(claims::place("web_read", &json!({"url":url})));
            t.opened_urls.insert(page_address(url));
            text.push_str(&format!("\n\n[S{}] {url}\n{page}", self.sources.len()));
        }
        result["text"] = json!(text);
        Ok(result)
    }
}
