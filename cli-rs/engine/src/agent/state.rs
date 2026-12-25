//! What one request has done so far, and what it may still do.
use super::*;

#[derive(Default, Serialize, Deserialize)]
pub(super) struct Turn {
    /// The reply of the stopped request is what was said of it.
    #[serde(skip)]
    pub(super) spoken: bool,
    pub(super) window: Window,
    #[serde(skip)]
    pub(super) media: Vec<Original>,
    #[serde(skip)]
    pub(super) given: Given,
    pub(super) actions: Vec<String>,
    pub(super) loaded: Vec<String>,
    pub(super) outside: Vec<String>,
    /// Only words heard in what the computer plays asked for this, none of the user's.
    #[serde(skip)]
    pub(super) overheard: bool,
    /// Those of them that may name what it acts on, until the user takes the request over.
    #[serde(skip)]
    pub(super) heard: Vec<String>,
    /// Lists of files it read, and the paths in them. Such a path is none that a text named.
    #[serde(default)]
    pub(super) listings: Vec<String>,
    #[serde(default)]
    pub(super) paths: HashSet<String>,
    /// A checkpoint left out some of it. Only what the user named can be a target now.
    pub(super) outside_cut: bool,
    pub(super) seen: HashSet<String>,
    /// Look-ups allowed again since a summary took their results away: once each.
    pub(super) released: HashSet<String>,
    pub(super) challenges: HashSet<String>,
    pub(super) guide_pages: HashMap<String, (String, String)>,
    pub(super) released_guides: HashSet<String>,
    pub(super) file_reads: HashMap<String, Vec<String>>,
    pub(super) stale_edits: HashMap<String, Vec<String>>,
    pub(super) denied: bool,
    pub(super) edit_requested: Option<intent::Vote>,
    pub(super) interactive_auto: bool,
    pub(super) pending: usize,
    pub(super) plan_entries: Option<Vec<Value>>,
    /// Steps of work since the task list was last sent, from the first change on.
    pub(super) since_list: usize,
    pub(super) titled: bool,
    /// What tools returned, so none of it is saved as the user's own words.
    pub(super) results: Vec<String>,
    /// A checkpoint left out some of it. No note can be compared with it any more.
    pub(super) results_cut: bool,
    /// It read the user's own files, commands or conversations.
    #[serde(default)]
    pub(super) private: bool,
    /// The model saw a picture. No note can be compared with the words in it.
    #[serde(default)]
    pub(super) pictures: bool,
    pub(super) touched: Vec<String>,
    pub(super) activity: Vec<Value>,
    pub(super) reminded: bool,
    pub(super) wordless: bool,
    pub(super) reminders: u8,
    /// Code was written and no linter has passed since.
    pub(super) unlinted: bool,
    pub(super) lint_asks: u8,
    /// A command ran in this request, so the user did not rule them out.
    pub(super) commanded: bool,
    /// The guide for new projects was read, or the model was told to read it.
    pub(super) setup_known: bool,
    /// Code was written, or a linter is known to have failed, since the last time it was asked.
    pub(super) lint_moved: bool,
    pub(super) code_files: HashSet<String>,
    pub(super) reviewed: bool,
    /// The answer gave a figure without a look-up, so the next step has to call a tool.
    pub(super) must_look: bool,
    /// The one tool to call then.
    #[serde(default)]
    pub(super) look_with: Option<String>,
    /// An answer told what nothing had looked at, or asked what a try would have shown, and went
    /// back for that. Once for the user's words.
    pub(super) guess_asked: bool,
    /// A tool was called, and one that acts.
    #[serde(default)]
    pub(super) looked: bool,
    #[serde(default)]
    pub(super) tried: bool,
    /// Searches in a row that found nothing.
    #[serde(default)]
    pub(super) in_vain: usize,
    /// Actions that ran before any text from outside came in: the name and the arguments. They let
    /// a call run again, so no checkpoint can name one.
    #[serde(skip)]
    pub(super) before: Vec<(String, Value)>,
    /// A tool brought the text of an earlier conversation.
    #[serde(default)]
    pub(super) transcript: bool,
    /// How the model came to its latest reply.
    pub(super) thought: String,
    pub(super) stop: Option<String>,
    pub(super) rejected_batches: u8,
    /// Each call that worked, kept for the whole request: `seen` lets one be made again.
    #[serde(default)]
    pub(super) made: HashSet<String>,
    /// Whether a call of this answer worked that had not worked before.
    #[serde(default)]
    pub(super) progressed: bool,
    /// Answers in a row whose calls brought nothing new, and whether those were too many.
    #[serde(default)]
    pub(super) idle: usize,
    #[serde(default)]
    pub(super) stalled: bool,
    /// Look-ups on the web that brought something.
    #[serde(default)]
    pub(super) lookups: usize,
    /// No step or call is left for more work.
    #[serde(default)]
    pub(super) over: bool,
    pub(super) evidence: HashSet<String>,
    /// How often each command gave the same result since the last change to a file.
    #[serde(default)]
    pub(super) runs: HashMap<String, usize>,
    pub(super) inspection_keys: HashSet<String>,
    /// Previews and served sites, allowed again once the files may have changed.
    pub(super) view_keys: HashSet<String>,
    /// Commands, allowed again once something has changed: a test after its fix.
    pub(super) command_keys: HashSet<String>,
    /// Calls that the other side refused before they began, allowed again once another call worked: what
    /// they lacked may be there.
    #[serde(default)]
    pub(super) refused_keys: HashSet<String>,
    pub(super) search_urls: HashSet<String>,
    pub(super) opened_urls: HashSet<String>,
    pub(super) searches: SearchLimits,
}

/// How often a command may give the same result in one request before it counts as going nowhere.
const SAME_RUNS: usize = 3;

/// One name for a call. The first part of a guide is the same whether it is asked for by number.
fn call_key(name: &str, args: &Value) -> String {
    if name == "read_skill" && args["part"] == 1 {
        let mut whole = args.clone();
        whole.as_object_mut().map(|args| args.remove("part"));
        return digest(&format!("{name}:{whole}"));
    }
    digest(&format!("{name}:{args}"))
}

impl Turn {
    pub(super) fn new_call(&mut self, name: &str, args: &Value) -> bool {
        let defined = self.given.defined(name).is_some();
        match name {
            "no_action" => true,
            // What a command printed is another thing each time.
            "command_output" | "stop_command" if !defined => true,
            "read_guide" if !defined => self.seen.insert(Self::guide_key(args)),
            "list_files" | "search_files" | "read_file" | "web_search" | "web_read"
            | "reddit_search" | "reddit_read"
                if !defined =>
            {
                let key = digest(&format!("{name}:{args}"));
                self.inspection_keys.insert(key.clone());
                self.seen.insert(key)
            }
            _ => {
                let key = call_key(name, args);
                if self.given.kind(name) == "run_command" {
                    self.command_keys.insert(key.clone());
                }
                if self.given.defined(name).is_some() && !self.given.acts(name) {
                    self.inspection_keys.insert(key.clone());
                }
                if name.starts_with("preview_")
                    || name == "serve_site"
                    || self.given.defined(name).is_some()
                {
                    self.view_keys.insert(key.clone());
                }
                self.seen.insert(key)
            }
        }
    }

    /// Whether this call of a defined tool would be the same as an earlier one.
    pub(super) fn made(&self, name: &str, args: &Value) -> bool {
        self.seen.contains(&call_key(name, args))
    }

    /// The call was not made after all, so it is not made again when it comes once more.
    pub(super) fn forget_call(&mut self, name: &str, args: &Value) {
        self.seen.remove(&call_key(name, args));
    }

    /// Another process goes on. It has read no file yet, and changes only what it has read, so
    /// every page may be asked for again.
    pub(super) fn read_afresh(&mut self) {
        for key in self.file_reads.drain().flat_map(|(_, keys)| keys) {
            self.seen.remove(&key);
        }
    }

    /// Every page of the file may be read again, by its `revision_key`.
    pub(super) fn forget_reads(&mut self, file: &str) {
        for read in self.file_reads.remove(file).into_iter().flatten() {
            self.seen.remove(&read);
        }
    }

    pub(super) fn guide_key(args: &Value) -> String {
        let target = if args["id"] == "frontend_design" {
            args["target"].as_str().unwrap_or("web")
        } else {
            "web"
        };
        let offset = args["offset"].as_u64().unwrap_or(0);
        digest(&format!("read_guide:{}:{target}:{offset}", args["id"]))
    }

    pub(super) fn guide_delivered(&mut self, args: &Value, uid: &str, content: &str) {
        let key = Self::guide_key(args);
        if !self.released_guides.contains(&key) {
            self.guide_pages
                .insert(key, (uid.to_owned(), digest(content)));
        }
    }

    // Only a complete result in the next request still informs the model. A
    // summary, a shortened page and an assistant quoting a tool are insufficient.
    pub(super) fn visible_guides(&mut self, messages: &Value) {
        self.guide_pages.retain(|key, (uid, hash)| {
            let visible = messages.as_array().into_iter().flatten().rev().any(|m| {
                m["role"] == "tool"
                    && m["tool_call_id"].as_str() == Some(uid.as_str())
                    && m["content"]
                        .as_str()
                        .is_some_and(|text| digest(text) == *hash)
            });
            if !visible {
                self.seen.remove(key);
                self.released_guides.insert(key.clone());
            }
            visible
        });
    }

    // Only invalidate reads of this file. A stale edit never started and can
    // only be proposed again after a successful read. Local still checks its
    // revision, authorization and exact approval independently.
    pub(super) fn file_revision(
        &mut self,
        revision_key: &dyn Fn(&str) -> Option<String>,
        name: &str,
        args: &Value,
        result: &Value,
    ) {
        let kind = self.given.kind(name);
        // What a defined tool shows can change with any action.
        let ran =
            result["ok"] == true || self.given.defined(name).is_some() && result["acted"] == true;
        let acted = ran && self.given.acts(name);
        let own = call_key(name, args);
        let changed = kind == "run_command" && result["started"] == true
            || kind == "write_file" && result["ok"] == true;
        if changed || kind.starts_with("preview_") && result["ok"] != true {
            for key in self.view_keys.drain() {
                self.seen.remove(&key);
            }
        } else if acted && !kind.starts_with("preview_") && kind != "serve_site" {
            for key in self.view_keys.extract_if(|key| *key != own) {
                self.seen.remove(&key);
            }
        }
        if changed {
            for key in self.command_keys.extract_if(|key| *key != own) {
                self.seen.remove(&key);
            }
        }
        if kind == "run_command" && result["started"] == true {
            for key in self.file_reads.drain().flat_map(|(_, keys)| keys) {
                self.seen.remove(&key);
            }
        }
        if !matches!(kind, "read_file" | "write_file") {
            return;
        }
        let Some(path) = args["path"].as_str().and_then(revision_key) else {
            return;
        };
        let key = || digest(&format!("{name}:{args}"));
        let stale = result["category"] == "stale"
            && result["started"] == false
            && result["uncertain"] != true;
        if stale || name == "write_file" && result["ok"] == true {
            self.forget_reads(&path);
        }
        if name == "write_file" && result["reason"] == "review" {
            self.seen.remove(&key()); // the same call again is the answer to it
        }
        if stale
            && name == "write_file"
            && matches!(
                args["mode"].as_str(),
                Some("edit" | "append" | "write" | "restore")
            )
        {
            self.stale_edits
                .entry(path.to_owned())
                .or_default()
                .push(key());
        }
        if name == "read_file" && result["ok"] == true {
            self.file_reads
                .entry(path.to_owned())
                .or_default()
                .push(key());
            for value in self.stale_edits.remove(&path).into_iter().flatten() {
                self.seen.remove(&value);
            }
        }
    }
    pub(super) fn counts_call(name: &str, unrestricted: bool) -> bool {
        name != "no_action" && !unrestricted
    }
    pub(super) fn observe(&mut self, name: &str, result: &Value, fresh: bool) {
        self.note_progress(name, result["ok"] == true, fresh);
        if fresh && (result["ok"] == true || result["dispatched"] == true) {
            self.searches
                .record(self.given.kind(name), result["ok"] == true);
        }
        if self.given.kind(name) == "run_command" && result["ends"] == true && result["ok"] != true
        {
            let text = result["text"].as_str().unwrap_or("Command stopped.");
            self.stop = Some(redacted(text));
        }
    }
    /// Note a call that worked. The same one again is no progress, even where it may be repeated.
    pub(super) fn worked(&mut self, name: &str, args: &Value) {
        if name != "no_action" {
            let is_new = self.made.insert(digest(&format!("{name}:{args}")));
            self.progressed |= is_new;
            if is_new {
                for key in self.refused_keys.drain() {
                    self.seen.remove(&key);
                }
            }
        }
    }
    /// Note a call that the other side did not begin.
    pub(super) fn turned_away(&mut self, name: &str, args: &Value) {
        if self.given.marked(name, "checked") {
            self.refused_keys.insert(call_key(name, args));
        }
    }
    /// Count an answer whose calls have all ended. True once too many in a row made nothing new.
    pub(super) fn stalls(&mut self, most: Option<usize>) -> bool {
        self.idle = if std::mem::take(&mut self.progressed) {
            0
        } else {
            self.idle + 1
        };
        self.stalled = most.is_some_and(|most| self.idle >= most);
        self.stalled
    }
    pub(super) fn report_only(&self) -> bool {
        self.over || self.stalled || self.rejected_batches >= 3
    }
    pub(super) fn revisit(&mut self) {
        self.rejected_batches = 0;
        self.evidence.clear();
        for key in self.inspection_keys.drain() {
            self.seen.remove(&key);
        }
    }
    /// A summary replaced earlier results, so each look-up may be made once more. Only once:
    /// otherwise reading the same large file could go on forever.
    pub(super) fn condensed(&mut self) {
        self.rejected_batches = 0;
        self.evidence.clear();
        for key in std::mem::take(&mut self.inspection_keys) {
            if self.released.insert(key.clone()) {
                self.seen.remove(&key);
            }
        }
    }
    pub(super) fn stagnant(&mut self, name: &str, args: &Value, result: &Value) -> bool {
        if name == "command_output" {
            // Waiting is work. Asking again and again without it is not.
            let waited = args["wait_s"].as_u64().unwrap_or(0) > 0;
            let news = result["text"].as_str().is_some_and(|text| !text.is_empty());
            return !waited && !news && result["running"] != false;
        }
        if matches!(name, "list_files" | "search_files" | "read_file") {
            if result["ok"] != true {
                return true;
            }
            // A search can quote different lines while supplying nothing
            // beyond a complete, already delivered revision. A partial read
            // cannot establish that, and subsequent pages still count.
            let revision = |row: &Value| {
                digest(&json!(["complete", row["path"], row["revision"]]).to_string())
            };
            // read_file counts lines, from one.
            let first = u64::from(name == "read_file");
            if args["offset"].as_u64().unwrap_or(0) <= first {
                if name == "read_file"
                    && args["from_line"].as_u64().unwrap_or(1) == 1
                    && args["from_char"].as_u64().unwrap_or(1) == 1
                    && result["truncated"] == false
                {
                    self.evidence.insert(revision(result));
                }
                // The names of files or a count are not in the files that were read.
                if name == "search_files"
                    && args["query"].is_string()
                    && args["mode"].as_str().is_none_or(|mode| mode == "content")
                    && let Some(rows) = result["entries"].as_array()
                    && !rows.is_empty()
                    && rows
                        .iter()
                        .all(|row| self.evidence.contains(&revision(row)))
                {
                    return true;
                }
            }
            // Different searches may deliver exactly the same observations.
            // Cursor hashes bind the query itself, so compare delivered rows.
            // Nothing found is news about that one search, so its own words count then.
            let empty = result["entries"].as_array().is_some_and(Vec::is_empty);
            let key = json!([
                name,
                result["path"],
                result["entries"],
                result["text"],
                result["next_offset"],
                if name == "read_file" {
                    &result["revision"]
                } else {
                    &Value::Null
                },
                if empty { args } else { &Value::Null }
            ]);
            return !self.evidence.insert(digest(&key.to_string()));
        }
        if matches!(
            name,
            "web_search" | "web_read" | "reddit_search" | "reddit_read"
        ) {
            if result["ok"] != true {
                let key = json!([name, "err", args]);
                return !self.evidence.insert(digest(&key.to_string()));
            }
            let raw = result["text"].as_str().unwrap_or_default();
            let body = if matches!(name, "web_search" | "reddit_search")
                && raw.starts_with("Results for ")
                && let Some((_, rest)) = raw.split_once('\n')
            {
                rest
            } else {
                raw
            };
            let key = json!([name, body]);
            return !self.evidence.insert(digest(&key.to_string()));
        }
        if name == "write_file" && result["ok"] == true {
            if result["changes"] == 0 {
                return true;
            }
            self.runs.clear();
        }
        if result["ok"] == true && matches!(name, "write_file" | "run_command") {
            self.evidence.clear();
        }
        if name == "run_command" && result["started"] == true {
            let key = json!([args["command"], result["exit_code"], result["text"]]);
            let times = self.runs.entry(digest(&key.to_string())).or_default();
            *times += 1;
            return *times > SAME_RUNS;
        }
        result["started"] != true
            && result["dispatched"] != true
            && result["uncertain"] != true
            && result["ok"] != true
            && matches!(
                result["reason"].as_str(),
                Some(
                    "duplicate"
                        | "repeated"
                        | "invalid_arguments"
                        | "invalid_tasks"
                        | "invalid"
                        | "review"
                        | "denied"
                        | "action_limit"
                        | "edit_denied"
                        | "blocked"
                        | "edit_scope"
                        | "cursor_mismatch"
                        | "stale"
                )
            )
    }
    /// A second look in vain asks for thought, not for a wider search. Once this request changed a file,
    /// such a look is a check that nothing was left over.
    pub(super) fn fruitless_hint(
        &mut self,
        name: &str,
        args: &Value,
        result: &Value,
    ) -> Option<&'static str> {
        static LOOKS: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
            regex::Regex::new(r"(?i)\b(?:select|find|findstr|e?grep|rg|ag|fd|locate|select-string|get-childitem|where-object)\b").unwrap()
        });
        let text = result["text"].as_str().unwrap_or_default();
        let vain = match name {
            "search_files" if result["ok"] == true => {
                result["entries"].as_array().is_some_and(Vec::is_empty)
            }
            "run_command" if LOOKS.is_match(args["command"].as_str().unwrap_or_default()) => {
                matches!(result["exit_code"].as_i64(), Some(0 | 1))
                    && matches!(text.trim(), "exit 0" | "exit 1")
            }
            "write_file" => false,
            // Looking around says nothing of whether the search is a good one.
            _ => return None,
        };
        let checks = !self.touched.is_empty();
        self.in_vain = if vain && !checks { self.in_vain + 1 } else { 0 };
        match self.in_vain {
            2 => Some(notes::NOTHING_FOUND),
            // Said again after each further one, as nothing else ends the search.
            4.. => Some(notes::STOP_LOOKING),
            _ => None,
        }
    }
    pub(super) fn web_retry_hint(
        &mut self,
        name: &str,
        args: &Value,
        result: &Value,
        stagnant: bool,
    ) -> Option<&'static str> {
        if name == "web_search" && result["ok"] == true {
            let text = result["text"].as_str().unwrap_or_default();
            for line in text.lines() {
                let trimmed = line.trim();
                if trimmed.starts_with("http://") || trimmed.starts_with("https://") {
                    self.search_urls.insert(page_address(trimmed));
                }
            }
            if stagnant
                && self
                    .search_urls
                    .iter()
                    .any(|u| !self.opened_urls.contains(u))
            {
                return Some(
                    const {
                        jarvis_contracts::TEXTS
                            .at("web_note")
                            .at("same_results")
                            .words()
                    },
                );
            }
        } else if name == "web_read"
            && let Some(raw) = args["url"].as_str()
        {
            let target = page_address(raw);
            self.opened_urls.insert(target.clone());
            if result["ok"] == true && stagnant {
                return Some(
                    "Note: this page gave the same text as before. Another read of it will not help. Use a different source, or say what could not be found.",
                );
            }
            if result["ok"] != true
                && !self.search_urls.contains(&target)
                && self
                    .search_urls
                    .iter()
                    .any(|u| !self.opened_urls.contains(u))
            {
                return Some(
                    const {
                        jarvis_contracts::TEXTS
                            .at("web_note")
                            .at("unknown_url")
                            .words()
                    },
                );
            }
        }
        None
    }
    pub(super) fn steered(&mut self) {
        self.revisit();
        for key in self.command_keys.drain() {
            self.seen.remove(&key);
        }
        self.released.clear();
        (self.idle, self.stalled) = (0, false);
        self.searches = SearchLimits::default();
        self.edit_requested = None;
        self.guess_asked = false;
    }
    pub(super) fn vetoed(&self, name: &str) -> bool {
        matches!(
            self.edit_requested,
            Some(intent::Vote::Answer | intent::Vote::Incomplete)
        ) && self.changes(name)
            // These two are looked at one by one where they run.
            && !(self.interactive_auto
                && matches!(name, "write_file" | "run_command")
                && self.given.defined(name).is_none())
    }
    pub(super) fn blocked_after_denial(&self, name: &str) -> bool {
        self.changes(name) || self.given.outward(name)
    }
    fn changes(&self, name: &str) -> bool {
        self.given.acts(name)
            || matches!(name, "run_command" | "write_file" | "serve_site")
                && self.given.defined(name).is_none()
    }
    pub(super) fn offered(&self, name: &str) -> bool {
        !(self.searches.exhausted(self.given.kind(name))
            || self.vetoed(name)
            || self.denied && self.blocked_after_denial(name))
    }
    pub(super) fn note_progress(&mut self, name: &str, ok: bool, fresh: bool) {
        if name != "no_action" {
            self.reminded = false;
            if ok && fresh && name != "todo_write" {
                self.reminders = 0;
            }
        }
    }
}
