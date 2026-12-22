//! Check answer text against the tools that actually ran in this turn.
use regex::Regex;
use serde_json::Value;
use std::{collections::HashSet, sync::LazyLock};

macro_rules! pattern {
    ($source:expr) => {{
        static RE: LazyLock<Regex> = LazyLock::new(|| Regex::new($source).expect("answer pattern"));
        &*RE
    }};
}

#[derive(Default)]
pub struct Guard {
    worked: bool,
    wins: usize,
    /// Successful actions of earlier requests, which a recap may name.
    earlier: usize,
    /// Every tool this conversation called.
    called: HashSet<String>,
    sources: usize,
    uncertain: bool,
    missed: HashSet<(String, String)>,
    port: Option<u16>,
    /// The newest test run reported passes and no failures, and no file changed after it.
    tested: bool,
    /// A build or check exited with 0, and no file changed after it.
    built: bool,
    /// The page was opened in a browser and answered.
    watched: bool,
}

const SCOPE: &str = "Report what the runner observed and what remains unchecked. Use exact measurements and exit codes. Avoid general verification claims.";
const SITE: &str = "Lead with the checked URL and say when the server stops. Briefly state any real failure or unchecked behavior. Avoid broad testing claims.";

impl Guard {
    /// What earlier requests did, from the record and not from what their answers said.
    pub fn after(turns: &[Value]) -> Self {
        let mut guard = Self::default();
        for turn in turns {
            let actions = turn["actions"].as_str().unwrap_or_default();
            for name in actions.split(", ").filter(|name| !name.is_empty()) {
                guard.earlier += 1;
                guard.called.insert(name.to_owned());
            }
            for message in turn["work"].as_array().into_iter().flatten() {
                for call in message["tool_calls"].as_array().into_iter().flatten() {
                    if let Some(name) = call["function"]["name"].as_str() {
                        guard.called.insert(name.to_owned());
                    }
                }
            }
        }
        guard
    }

    /// Read only the runner's status fields. The text may come from a file, command or website.
    pub fn observe(&mut self, name: &str, args: &Value, result: &Value) {
        let Some(spec) = crate::tools::lookup(name) else {
            return;
        };
        self.called.insert(name.to_owned());
        if matches!(
            name,
            "no_action" | "todo_write" | "use_tools" | "read_guide"
        ) {
            return;
        }
        let ok = result["ok"] == true
            && result["uncertain"] != true
            && (name != "run_command" || result["exit_code"] == 0);
        self.worked |= ok;
        if matches!(name, "read_file" | "web_read" | "reddit_read")
            && ok
            && result["snippets_only"] != true
        {
            self.sources += 1;
        }
        // A search can open its first results as well.
        if name == "web_search" && ok {
            self.sources += result["read"].as_u64().unwrap_or(0) as usize;
        }
        if spec["effect"] != true && name != "preview_inspect" {
            return;
        }
        // A successful retry can resolve that failure, never a failure on another target.
        let target = ["path", "output", "command", "handle", "id"]
            .iter()
            .find_map(|key| args[*key].as_str())
            .unwrap_or_default();
        // Each look at a preview gets a new handle, so any later one that works settles it.
        let attempt = if name.starts_with("preview_") {
            ("preview".to_owned(), String::new())
        } else {
            (name.to_owned(), target.to_owned())
        };
        if name == "run_command" && result["exit_code"].is_i64() {
            if let Some(counts) = result["test_tail"]
                .as_str()
                .and_then(crate::project::test_summary)
            {
                self.tested = ok && all_passed(&counts);
            }
            if pattern!(r"(?i)\b(?:build|check|tsc|lint|clippy|typecheck)\b").is_match(target) {
                self.built = ok;
            }
        }
        if name.starts_with("preview_") && name != "preview_close" {
            self.watched = ok;
        }
        if !ok && refused_early(result) {
            return; // It never ran. A corrected call is a new attempt.
        }
        if ok {
            if name == "write_file" {
                self.tested = false;
                self.built = false;
                self.watched = false;
            }
            if name == "run_command" {
                let ran = programs(target);
                self.missed.retain(|(op, command)| {
                    let failed = programs(command);
                    op != "run_command" || failed.is_empty() || !failed.is_subset(&ran)
                });
            }
            self.wins += usize::from(spec["effect"] == true);
            self.missed.remove(&attempt);
            if name == "serve_site" {
                self.port = result["port"]
                    .as_u64()
                    .and_then(|p| u16::try_from(p).ok())
                    .filter(|p| *p > 0);
            }
        } else {
            self.missed.insert(attempt);
            self.uncertain |= result["uncertain"] == true;
        }
    }

    pub fn review(&self, reply: &str) -> Result<String, String> {
        let words = visible(reply, false);
        self.check(&words)?;
        Ok(self.with_site(words))
    }

    /// The answer after two corrections: the model's own words, with what they could not show.
    /// Words about work that never happened are not repeated.
    pub fn caveat(&self, reply: &str) -> String {
        let words = visible(reply, false);
        let prose = code().replace_all(&words, "`code`");
        if words.is_empty()
            || !self.worked && !self.recap(&prose)
            || invalid_citation(&prose, self.sources).is_some()
        {
            return self.fallback();
        }
        if self.uncalled(&words).is_some() {
            return self.fallback();
        }
        let note = if self.uncertain {
            "I couldn't confirm whether every action went through."
        } else if !self.missed.is_empty() {
            "Some actions failed or were refused, so part of this may be unfinished."
        } else {
            "I couldn't confirm every statement above."
        };
        format!("{}\n\nNote: {note}", self.with_site(words))
    }

    pub fn fallback(&self) -> String {
        if self.port.is_some() {
            self.with_site(String::new())
        } else if self.uncertain {
            "I couldn't confirm whether the action went through.".into()
        } else {
            "I couldn't confirm that the requested work was completed.".into()
        }
    }

    fn with_site(&self, words: String) -> String {
        let Some(port) = self.port else { return words };
        let url = format!("http://127.0.0.1:{port}/");
        let links = pattern!(r"(?i)https?://(?:localhost|127\.0\.0\.1):\d+");
        let receipt = format!("Bun served the page at {url}\nKeep this chat open to use it.");
        if words.is_empty() {
            format!("{receipt}\nI could only confirm that the page loaded.")
        } else if links.is_match(&words) {
            // Only the address that was checked reaches the user. The rest of the answer stays.
            links
                .replace_all(&words, format!("http://127.0.0.1:{port}"))
                .into_owned()
        } else {
            format!("{receipt}\n\n{words}")
        }
    }

    /// A preview is replaceable. Wait for final review when a checked URL must lead the reply.
    pub fn preview(&self, draft: &str) -> Option<String> {
        if self.port.is_some() {
            return None;
        }
        let mut words = visible(draft, true);
        // Never stream the first half of an unsupported report after a refusal.
        if self.uncertain || !self.missed.is_empty() {
            let end = pattern!(r"[.!?](?:\s|$)|\n")
                .find_iter(&words)
                .last()?
                .end();
            words.truncate(end);
            words.truncate(words.trim_end().len());
        }
        self.check(&words).ok()?;
        Some(words)
    }

    /// The answer talks about earlier requests, and some of them did something.
    fn recap(&self, words: &str) -> bool {
        self.earlier > 0 && pattern!(r"(?i)\b(?:earlier|previously|so far)\b").is_match(words)
    }

    /// A tool that acts, which the answer says was called although it never was.
    fn uncalled(&self, words: &str) -> Option<String> {
        let clauses = pattern!(r"[.!?;:,]\s+|\s[‒–—―-]+\s|\n+");
        let named = pattern!(r#"\b([a-z]+(?:_[a-z]+)*)[`"*]* tool\b"#);
        let past = pattern!(
            r"(?i)\b(?:called|did call|used|did use|ran|invoked|returned|saved|succeeded|completed|confirmed)\b"
        );
        let unsure = pattern!(
            r"(?i)\b(?:not|no|never|nothing|without|if|can|could|will|would|should|must|cannot)\b|n['’]t\b"
        );
        clauses
            .split(words)
            .filter(|clause| past.is_match(clause) && !unsure.is_match(clause))
            .flat_map(|clause| named.captures_iter(clause))
            .map(|cap| cap[1].to_owned())
            .find(|name| {
                !self.called.contains(name)
                    && crate::tools::lookup(name).is_some_and(|spec| spec["effect"] == true)
            })
    }

    fn check(&self, words: &str) -> Result<(), String> {
        if words.is_empty() {
            return Err(
                "Give the answer in plain text. Omit internal notes, reasoning and tool calls."
                    .into(),
            );
        }
        let prose = code().replace_all(words, "`code`");
        if let Some(bad) = invalid_citation(&prose, self.sources) {
            return Err(if self.sources == 0 {
                format!(
                    "You cited [S{bad}], but no file or page was opened in this turn. Look up and read a source first, or answer without [S-number] citations."
                )
            } else {
                format!(
                    "You cited [S{bad}], which is outside the opened sources ([S1]..[S{}]). Cite only sources actually opened in this turn.",
                    self.sources
                )
            });
        }
        if let Some(name) = self.uncalled(words) {
            return Err(format!(
                "No {name} call was made in this conversation, so it returned nothing and saved nothing. If the user asked for it, call {name} now. Otherwise say plainly that it was not done."
            ));
        }
        let unresolved = self.uncertain || !self.missed.is_empty();
        let report = if unresolved {
            prose.into_owned()
        } else {
            report_of(&prose)
        };
        let worked = self.worked && !unresolved;
        let deeds = claimed_deeds(&report, worked);
        let about_tests = pattern!(
            r"(?i)\b(?:tests?|suite) (?:all )?(?:(?:has|have) )?(?:passed|(?:is|are) green)\b"
        );
        let shown = worked
            && if about_tests.is_match(&report) {
                self.tested
            } else {
                self.tested || self.built || self.watched
            };
        if !shown && verification_claim(&report, deeds) {
            return Err(if self.port.is_some() { SITE } else { SCOPE }.into());
        }
        if deeds > 0 && unresolved {
            return Err("An action failed, was refused or has an uncertain outcome. Describe the failure and what remains unresolved. Do not claim completion.".into());
        }
        let recap = if self.recap(&report) { self.earlier } else { 0 };
        if deeds > self.wins + recap {
            return Err(if self.wins == 0 {
                "No action has run in this request. If the user asked for one, call the tool now and answer after its result. If you mean earlier requests, say so with the word earlier. Otherwise do not say it is done."
            } else {
                "The successful actions do not support that report. State only what the tool results show, including anything left undone."
            }
            .into());
        }
        Ok(())
    }
}

/// `[S1]` means nothing to a reader, so each label becomes a link to its page or the file's path.
pub fn cited(reply: &str, places: &[String]) -> String {
    let runs: Vec<_> = prose_tags(pattern!(r"[ \t]*\[S\d+\](?:[ \t,]*\[S\d+\])*"), reply)
        .map(|run| {
            let mut names: Vec<&str> = vec![];
            for cap in pattern!(r"\[S(\d+)\]").captures_iter(run.as_str()) {
                let place = cap[1]
                    .parse::<usize>()
                    .ok()
                    .and_then(|n| places.get(n.checked_sub(1)?));
                if let Some(place) = place.filter(|p| !p.is_empty() && !names.contains(&p.as_str()))
                {
                    names.push(place);
                }
            }
            (run.range(), names)
        })
        .collect();
    let mut out = String::new();
    let mut from = 0;
    for (at, (range, names)) in runs.iter().enumerate() {
        out.push_str(&reply[from..range.start]);
        // Lines that share a source name it once, at the last of them.
        let again = runs.get(at + 1).is_some_and(|(next, same)| {
            same == names && !reply[range.end..next.start].contains("\n\n")
        });
        if !names.is_empty() && !again {
            let gap = if out.is_empty() || out.ends_with('\n') {
                ""
            } else {
                " "
            };
            out.push_str(&format!("{gap}({})", names.join(", ")));
        }
        from = range.end;
    }
    out.push_str(&reply[from..]);
    out
}

/// How an answer names what a read opened: a web page by its site, a file by its path.
pub fn place(name: &str, args: &Value) -> String {
    if name == "read_file" {
        let path = args["path"].as_str().unwrap_or_default().trim();
        return if path.is_empty() || path.contains(['`', '\n']) {
            String::new()
        } else {
            format!("`{path}`")
        };
    }
    let raw = args["url"].as_str().unwrap_or_default();
    let Ok(mut page) = url::Url::parse(raw.trim()) else {
        return String::new();
    };
    if !matches!(page.scheme(), "http" | "https") {
        return String::new();
    }
    let _ = page.set_username("");
    let _ = page.set_password(None);
    let Some(host) = page.host_str().map(str::to_owned) else {
        return String::new();
    };
    let link = crate::storage::redacted(page.as_str())
        .replace('(', "%28")
        .replace(')', "%29");
    format!("[{}]({link})", host.trim_start_matches("www."))
}

fn all_passed(counts: &str) -> bool {
    let mut passed = false;
    for item in counts.split(", ") {
        let Some((n, label)) = item.split_once(' ') else {
            return false;
        };
        match label {
            "passed" => passed = n != "0",
            "failed" | "error" | "errors" if n != "0" => return false,
            _ => {}
        }
    }
    passed
}

/// A call turned away for its form, before anything was asked or done.
fn refused_early(result: &Value) -> bool {
    result["started"] != true
        && result["uncertain"] != true
        && matches!(
            result["reason"].as_str(),
            Some("invalid_arguments" | "invalid" | "stale" | "duplicate" | "read_required")
        )
}

/// The programs a command line runs, without folder changes and output filters.
fn programs(command: &str) -> HashSet<String> {
    pattern!(r"&&|\|\||[;|\n]")
        .split(command)
        .filter_map(|part| {
            let mut words = part.split_whitespace();
            let first = words.next()?;
            if matches!(
                first,
                "cd" | "echo" | "ls" | "pwd" | "tail" | "head" | "grep" | "cat" | "true"
            ) {
                return None;
            }
            Some(
                match words.next().filter(|w| !w.starts_with(['-', '2', '>'])) {
                    Some(second) => format!("{first} {second}"),
                    None => first.to_owned(),
                },
            )
        })
        .collect()
}

fn invalid_citation(prose: &str, opened: usize) -> Option<usize> {
    pattern!(r"\[S(\d+)\]")
        .captures_iter(prose)
        .filter_map(|cap| cap[1].parse::<usize>().ok())
        .find(|&n| n == 0 || n > opened)
}

fn verification_claim(report: &str, deeds: usize) -> bool {
    let direct = pattern!(r"(?i)\b(?:i|we)(?:['’]ve| have)? (?:also |just )?(?:verified|tested)\b");
    let passed = pattern!(concat!(
        r"(?im)(?:^|[.!?;:,]\s+)\s*[-*# ]*(?:(?:the|all|\d+) )*",
        r"(?:tests?|checks?|build|suite) (?:all )?(?:(?:has|have) )?",
        r"(?:passed|(?:is|are) green)\b"
    ));
    direct.is_match(report)
        || passed.is_match(report)
        || deeds > 0 && pattern!(r"(?i)\b(?:verified|tested)\b").is_match(report)
}

fn code() -> &'static Regex {
    pattern!(r"(?s)```.*?(?:```|$)|`[^`\n]*`")
}

fn prose_tags<'a>(tags: &'static Regex, raw: &'a str) -> impl Iterator<Item = regex::Match<'a>> {
    let mut spans = code().find_iter(raw).peekable();
    tags.find_iter(raw).filter(move |tag| {
        while spans.peek().is_some_and(|s| s.end() <= tag.start()) {
            spans.next();
        }
        spans.peek().is_none_or(|s| s.start() > tag.start())
    })
}

/// What the model wrote for the user, without its thinking, tool markup or copied history marks.
pub fn spoken(raw: &str) -> String {
    visible(raw, false)
}

/// Results reach the model inside `<data origin="web">`. It sometimes copies that around a source.
fn unwrapped(text: String, streaming: bool) -> String {
    let tags = pattern!(
        r#"(?i)<data origin="[a-z_]*">\s*|\s*</data>|&lt;data origin="[a-z_]*"&gt;\s*|\s*&lt;/data&gt;"#
    );
    let mut out = String::new();
    let (mut from, mut open) = (0, 0usize);
    for tag in prose_tags(tags, &text) {
        if tag.as_str().trim_start().contains("/data") {
            if open == 0 {
                continue;
            }
            open -= 1;
        } else {
            open += 1;
        }
        out.push_str(&text[from..tag.start()]);
        from = tag.end();
    }
    out.push_str(&text[from..]);
    if streaming && let Some(at) = out.rfind(['<', '&']) {
        // Wait until it is clear whether this is such a tag.
        let tail = out[at..].to_ascii_lowercase();
        let tag = [
            "<data origin=\"",
            "</data>",
            "&lt;data origin=\"",
            "&lt;/data&gt;",
        ]
        .iter()
        .any(|tag| tag.starts_with(&tail) || tail.starts_with(tag) && !tag.contains('/'));
        if tag {
            out.truncate(out[..at].trim_end().len());
        }
    }
    out
}

fn visible(raw: &str, streaming: bool) -> String {
    unwrapped(without_markup(raw, streaming), streaming)
}

// Tool markup written as prose never ran. Code spans in a coding answer are literal.
fn without_markup(raw: &str, streaming: bool) -> String {
    let start = raw.trim_start().to_ascii_lowercase();
    if streaming && !start.is_empty() && "[thinking]".starts_with(&start) {
        return String::new(); // Wait until it is clear what this is.
    }
    let raw = pattern!(r"(?i)^\s*\[/?think(?:ing)?\]\s*").replace(raw, "");
    let raw = raw.as_ref();
    let tags = pattern!(r"(?i)</?(?:think(?:ing)?|tool_call|function(?:=[^>\s]*)?)\s*>");
    let mut words = String::new();
    let mut from = 0;
    let mut hidden = 0usize;
    for tag in prose_tags(tags, raw) {
        let name = tag.as_str().to_ascii_lowercase();
        if name.starts_with("<think") {
            if hidden == 0 {
                words.push_str(&raw[from..tag.start()]);
            }
            hidden += 1;
        } else if name.starts_with("</think") {
            hidden = hidden.saturating_sub(1);
            from = tag.end();
        } else if hidden == 0 {
            return own_words(words + &raw[from..tag.start()], streaming);
        }
    }
    if hidden == 0 {
        words.push_str(&raw[from..]);
    }
    if let Some(start) = words.rfind('<') {
        let tail = words[start..].to_ascii_lowercase();
        if [
            "<tool_call>",
            "</tool_call>",
            "<function=",
            "</function>",
            "<think>",
            "</think>",
            "<thinking>",
            "</thinking>",
        ]
        .iter()
        .any(|tag| tag.starts_with(&tail))
            || (tail.starts_with("<function=") && !tail.contains('>'))
        {
            words.truncate(start);
        }
    }
    own_words(words, streaming)
}

const MARKS: &[&str] = &[
    "(answered in the chat)",
    "(answered aloud)",
    "(typed in the chat)",
    "(said aloud)",
    "(a scheduled request ran)",
    "no_action:",
];
const NOTES: &[&str] = &["[looked up:", "[actions taken:", "[system note:"];

fn note_end(words: &str) -> Option<usize> {
    let mut depth = 0;
    for (i, byte) in words.bytes().enumerate() {
        match byte {
            b'[' => depth += 1,
            b']' => depth -= 1,
            _ => continue,
        }
        if depth == 0 {
            return Some(i + 1);
        }
    }
    None
}

/// Remove only copied history prefixes and their matching closing tags, including escaped copies.
fn own_words(text: String, streaming: bool) -> String {
    let wrapper = pattern!(r#"(?i)^(?:<data origin="[a-z_]*">|&lt;data origin="[a-z_]*"&gt;)"#);
    let lower = text.to_ascii_lowercase();
    let mut rest = lower.trim();
    let mut wrappers = [0usize; 2];
    loop {
        if let Some(mark) = MARKS.iter().find(|m| rest.starts_with(**m)) {
            rest = &rest[mark.len()..];
        } else if let Some(label) = pattern!(r"^no_action\s*:").find(rest) {
            rest = &rest[label.end()..];
        } else if NOTES.iter().any(|n| rest.starts_with(n)) {
            let Some(end) = note_end(rest).or_else(|| {
                (!streaming)
                    .then(|| rest.find(']').map(|i| i + 1))
                    .flatten()
            }) else {
                return String::new();
            };
            rest = &rest[end..];
        } else if let Some(tag) = wrapper.find(rest) {
            wrappers[usize::from(rest.starts_with('&'))] += 1;
            rest = &rest[tag.end()..];
        } else if rest.starts_with("system note:") || rest.starts_with("system check:") {
            rest = rest.split_once('\n').map_or("", |(_, tail)| tail);
        } else {
            break;
        }
        rest = rest.trim_start();
    }
    if streaming
        && (MARKS
            .iter()
            .chain(NOTES)
            .chain(&["system note:", "system check:", "<data ", "&lt;data "])
            .any(|mark| mark.starts_with(rest))
            || rest.starts_with("<data ") && !rest.contains('>')
            || rest.starts_with("&lt;data ") && !rest.contains("&gt;"))
    {
        return String::new();
    }
    let start = lower.trim_end().len().saturating_sub(rest.len());
    let body = &text[start..start + rest.len()];
    if wrappers == [0, 0] {
        return body.to_owned();
    }
    let mut out = String::new();
    let mut own = [0usize; 2];
    let mut from = 0;
    let tags = pattern!(r"(?i)<(?:data(?:\s[^>]*)?|/data)>|&lt;(?:data(?:\s.*?)?|/data)&gt;");
    for tag in prose_tags(tags, body) {
        let escaped = usize::from(tag.as_str().starts_with('&'));
        if !tag.as_str().starts_with("</") && !tag.as_str().starts_with("&lt;/") {
            own[escaped] += 1;
        } else if own[escaped] > 0 {
            own[escaped] -= 1;
        } else if wrappers[escaped] > 0 {
            wrappers[escaped] -= 1;
            let before = &body[from..tag.start()];
            let after = &body[tag.end()..];
            out.push_str(before.trim_end());
            let gap = &body[tag.start() - (before.len() - before.trim_end().len())
                ..body.len() - after.trim_start().len()];
            if gap.len() > tag.len() && !after.trim_start().is_empty() {
                out.push(if gap.contains('\n') { '\n' } else { ' ' });
            }
            from = body.len() - after.trim_start().len();
            if wrappers == [0, 0] {
                break;
            }
        }
    }
    out.push_str(&body[from..]);
    if streaming {
        for tag in ["</data>", "&lt;/data&gt;"] {
            for end in (1..tag.len()).rev() {
                if out
                    .get(out.len().saturating_sub(end)..)
                    .is_some_and(|tail| tail.eq_ignore_ascii_case(&tag[..end]))
                {
                    out.truncate(out.len() - end);
                    break;
                }
            }
        }
    }
    out.trim().to_owned()
}

// A document may quote instructions or a log. Only its opening and closing lines report work.
fn report_of(words: &str) -> String {
    let mut lines = words.lines().filter(|line| !line.trim().is_empty());
    if let Some(first) = lines.next()
        && lines.nth(1).is_some()
        && let Some(last) = lines.next_back()
    {
        return format!("{first}\n{last}");
    }
    words.to_owned()
}

const LEAD: &str = r"(?:(?:ok|okay|sure|sure thing|alright|right|done|got it|you got it|no problem|no worries|certainly|of course)[,.!]? )?";
const SUBJECT: &str = concat!(
    r"(?:(?:i've|i have|i) (?:just |now |also )?|(?:i'm|i am) (?:now |also )?|",
    r"(?:it's been|it's|it is|it has been|that's been|that's|that is) (?:now )?|now |",
    r"(?:playback|the (?:music|song|track)) (?:is |has been )?(?:now )?)"
);
const PAST: &str = concat!(
    r"paused|resumed|skipped|queued|added|saved|liked|started|stopped|switched|done|muted|",
    r"unmuted|opened|launched|written|created|appended|closed|killed|ended|deleted|removed|sent|",
    r"moved|patched|fixed|edited|updated|installed|renamed|scheduled|cancell?ed|focused|",
    r"enabled|disabled|replaced|taken|verified|tested"
);
const ACTIVE: &str = concat!(
    r"resuming|playing|skipping|wrote|played|suspending|restarting|shutting down|all set|ran|",
    r"turned (?:it |the volume |shuffle |repeat )?(?:up|down|on|off)|",
    r"(?:set|changed|lowered|raised|increased|decreased|upped|put) (?:it|that|this|",
    r"(?:the|your) (?:volume|music|song|track|playlist|queue|voice|style|language)|a|an)|",
    r"set to (?:\d+|ten|eleven|twelve|\w+teen|\w+ty)|",
    r"volume(?:'s| is| has been)? (?:now )?(?:set|changed|increased|decreased|raised|lowered|up|down|at)|",
    r"the volume(?:'s| is| has been)? (?:now )?(?:at (?:\d+|ten|eleven|twelve|\w+teen|\w+ty)|",
    r"(?:set|changed|raised|lowered|turned (?:up|down)) to)|",
    r"(?:shuffle|repeat)(?:'s| is)? (?:now )?(?:on|off|set)"
);
const GERUND: &str = r"(?i:playing|pausing|skipping|queueing|queuing|resuming|liking|saving|adding|changing|shuffling|repeating)";

fn claimed_deeds(reply: &str, worked: bool) -> usize {
    let mut text = reply.replace('’', "'").replace('？', "?");
    if worked && let Some(lead) = pattern!(r"(?i)^\s*(?:(?:ok|okay|alright|right)[,.!]? +)?(?:all )?(?:done|finished|set)\s*(?:[‒–—―-]+|[.!:,])\s+").find(&text)
        && !text.trim_end().ends_with('?') {
        text.drain(..lead.end());
    }
    let mut count = 0;
    let mut from = 0;
    for end in pattern!(r"[.!?;:]\s+|\n+").find_iter(&text) {
        count += sentence_deeds(&text[from..end.end()]);
        from = end.end();
    }
    count + sentence_deeds(&text[from..])
}

fn asks(words: &str) -> bool {
    if pattern!(
        r"(?i)^(?:do|does|did|shall|should|would|could|can|will|is|are|was|were|want|may)\b"
    )
    .is_match(words)
        && !pattern!(r"(?i)^\w+ do\b").is_match(words)
    {
        return true;
    }
    pattern!(r"(?i)\b(?:what|which|who|whom|where|when|why|how)\b")
        .find_iter(words)
        .any(|m| {
            !pattern!(r"(?i)^ (?:you|i|he|she|they|we|it|is|was|are|were)\b")
                .is_match(&words[m.end()..])
        })
}

fn sentence_deeds(sentence: &str) -> usize {
    let normalized = sentence.split_whitespace().collect::<Vec<_>>().join(" ");
    let text = normalized.trim_matches([
        '"', '\'', '“', '”', '‘', ')', ']', '(', '[', '*', '#', '-', ' ',
    ]);
    let direct = pattern!(r"(?i)^no (?:problem|worries)\b[,.!]?\s*").replace(text, "");
    if text.is_empty()
        || pattern!(r"(?i)\b(?:not|no|nothing|never|cannot|unable|failed|cant|couldnt)\b|n't\b").is_match(&direct)
        || pattern!(&format!(r"^(?i:{LEAD}){GERUND}\b(?:[^,.;:!?]{{0,40}}?\b(?:is|are|was|were|works|work|can|will|means|lets|makes|takes)\b|\s*,\s*{GERUND}\b)|^(?i:added to (?:that|this))\b")).is_match(text)
    {
        return 0;
    }
    let mut clauses = Vec::new();
    for (index, part) in pattern!(r"\s*(?:[‒–—―−]|--)\s*|\s-\s")
        .split(text)
        .enumerate()
    {
        let pieces: Vec<_> = part
            .split([',', '、', '，', '(', '['])
            .map(|s| {
                s.trim()
                    .trim_matches(['"', '\'', '“', '”', '‘', ')', ']', '*'])
            })
            .filter(|s| !s.is_empty())
            .collect();
        let lone = pattern!(&format!(r"^{GERUND}[.!]?$"));
        let listed = pieces.iter().filter(|piece| lone.is_match(piece)).count() > 1;
        for words in &pieces {
            let bare = !listed && !(pieces.len() > 1 && lone.is_match(words));
            clauses.push((*words, index > 0, bare));
        }
    }
    if text.trim_end_matches('!').ends_with('?') {
        if clauses
            .iter()
            .any(|(s, _, _)| s.to_ascii_lowercase().starts_with("or "))
            || clauses
                .iter()
                .take(clauses.len().saturating_sub(1))
                .any(|(s, _, _)| asks(s))
        {
            return 0;
        }
        clauses.pop();
    }
    clauses
        .into_iter()
        .map(|(words, dash, bare)| clause_deeds(words, dash, bare))
        .sum()
}

fn passive(words: &str) -> bool {
    let Some(caps) = pattern!(&format!(concat!(
        r"(?i)^(?:the |your |my |a |an )?([a-z]+)(?: ([a-z]+))?? ",
        r"(?:(?:(?:has|have|'s) been|is|are|'s) (?:now )?(?:{}|changed|set(?: for|[.!]?$))|taken|set(?: for|[.!]?$))"
    ), PAST)).captures(words) else {return false};
    let aux = pattern!(
        r"(?i)^(?:i|he|she|you|who|had|has|have|was|were|be|been|being|is|are|am|did|does|do|will|would|can|could|should|may|might|must)$"
    );
    !pattern!(r"(?i)^(?:then|and|so|but|it|that|this|there|which|what)\b").is_match(words)
        && !aux.is_match(&caps[1])
        && !caps.get(2).is_some_and(|m| {
            aux.is_match(m.as_str())
                || matches!(m.as_str().to_ascii_lowercase().as_str(), "they" | "we")
        })
}

fn clause_deeds(words: &str, dash: bool, bare: bool) -> usize {
    let claim = pattern!(&format!(r"(?i)^{LEAD}({SUBJECT})?(?:{PAST}|{ACTIVE})\b"));
    let direct = claim.captures(words).is_some_and(|m| {
        if !dash || m.get(1).is_some() {
            return true;
        }
        bare && pattern!(r"(?i)^(?: (?:it|that|this|now|for you))*[.!]?$")
            .is_match(&words[m.get(0).unwrap().end()..])
    });
    let opens = direct || (!dash && passive(words));
    let joined_subject = pattern!(&format!(
        r"(?i)\b(?:and|so|then|but)(?: then)? (?:i've|i have|i) (?:just |now |also |then )?(?:{PAST}|{ACTIVE})\b"
    ));
    let joined_bare = pattern!(
        r"(?i)\b(?:and|so|then|but)(?: then)? (?:patched|fixed|edited|updated|verified|tested|installed|renamed)\b"
    );
    let first_person = pattern!(r"(?i)\b(?:i|we|i've|we've|i'm|we're)\b").is_match(words);
    let joined = joined_subject.is_match(words) || (first_person && joined_bare.is_match(words));
    if !(opens || joined) || describes_prior_work(words) {
        return 0;
    }
    let more = pattern!(&format!(
        r"(?i)\b(?:and|then)(?: then)? (?:(?:i've|i have|i) )?(?:just |also |then )?(?:{PAST}|{ACTIVE})\b"
    ));
    (usize::from(opens) + more.find_iter(words).count()).max(1)
}

// Dates, bylines, timetables and remembered actions are descriptions of other events.
fn describes_prior_work(words: &str) -> bool {
    let earlier = pattern!(concat!(
        r"(?i)^(?:(?:and|so|but|then) )?i (?:saved|remembered|noted|stored|kept|wrote|",
        r"told|mentioned)\b.*\b(?:earlier|yesterday|last time|before|in (?:our|an|the) ",
        r"(?:last|earlier|previous|other) (?:chat|conversation|request|session))[.!]*$"
    ));
    if earlier.is_match(words)
        || pattern!(r"(?i)\b(?:ran (?:into|out|across|over)|liked songs)\b").is_match(words)
    {
        return true;
    }
    if pattern!(r"(?i)\b(?:i|we)\b").is_match(words) {
        return false;
    }
    let byline = pattern!(&format!(
        concat!(
            r"(?i:{}|{}) (?:by\b|(?:in|at|on|since|during|until|from) (?:version |v)?",
            r"(?:[A-Z0-9]|(?i:one|two|three|four|five|six|seven|eight|nine|ten|eleven|",
            r"twelve|noon|midnight)\b))|\b(?:1\d|20)\d\d\b"
        ),
        PAST, ACTIVE
    ));
    let timetable = pattern!(concat!(
        r"(?i)\bscheduled (?:until|till|from|between|to (?:run (?:from|until|till|through)|",
        r"begin|start|open|close|resume|launch))\b"
    ));
    let event = pattern!(concat!(
        r"(?i)\bscheduled to (?:last|end|finish|conclude|wrap up|return|come back|",
        r"arrive|depart|land|air|premiere)\b"
    ));
    byline.is_match(words)
        || event.is_match(words)
        || !pattern!(r"(?i)\byour\b").is_match(words) && timetable.is_match(words)
}

#[cfg(test)]
mod tests {
    use super::Guard;
    use serde_json::json;

    #[test]
    fn guidance_alone_cannot_support_a_completion_lead() {
        let mut guard = Guard::default();
        guard.observe(
            "read_guide",
            &json!({"id":"project_repair"}),
            &json!({"ok":true}),
        );
        assert!(guard.review("Done. Here are the next steps.").is_err());
        assert!(guard.preview("Done. Here are the next steps.").is_none());
        assert!(guard.review("I still need to inspect the project.").is_ok());
    }

    #[test]
    fn failed_check_cannot_confirm_a_verified_claim() {
        let mut guard = Guard::default();
        guard.observe(
            "run_command",
            &json!({"mode":"check","command":"false"}),
            &json!({"ok":false,"exit_code":1,"acted":true}),
        );
        let claim = "I verified the interaction.";
        assert!(guard.review(claim).is_err());
        assert!(guard.preview(claim).is_none());
        assert!(guard.review("The check exited with code 1.").is_ok());
        assert!(guard.review("No tests passed.").is_ok());
        for words in [
            "I verified no errors remain.",
            "Status\n- I verified the interaction.\nNext steps\nEnd.",
            "The build is green.",
        ] {
            assert!(guard.review(words).is_err(), "{words}");
            assert!(guard.preview(words).is_none(), "{words}");
        }
    }

    #[test]
    fn success_means_only_what_the_runner_observed() {
        let mut guard = Guard::default();
        guard.observe(
            "run_command",
            &json!({"mode":"check","command":"true"}),
            &json!({
                "ok":true,"exit_code":0,"text":"The tests passed."
            }),
        );
        assert!(guard.review("The command exited with code 0.").is_ok());
        assert!(guard.review("I tested the interaction.").is_err());
        assert!(guard.review("The tests passed.").is_err());
        assert!(guard.review("I ran the command.").is_ok());
        assert!(
            guard
                .review("I ran the command and fixed the typo.")
                .is_err()
        );
    }

    #[test]
    fn a_lookup_or_unrelated_edit_cannot_cover_a_refusal() {
        let mut guard = Guard::default();
        for origin in ["web", "file", "shell"] {
            guard.observe(
                "read_file",
                &json!({}),
                &json!({"origin":origin,"ok":true,"text":"I wrote it."}),
            );
        }
        assert!(guard.review("I wrote it.").is_err());
        guard.observe(
            "write_file",
            &json!({"path":"other.py"}),
            &json!({"ok":false,"reason":"denied"}),
        );
        guard.observe(
            "write_file",
            &json!({"path":"widget.py"}),
            &json!({"ok":true}),
        );
        assert!(guard.review("Done. I edited other.py.").is_err());
        assert!(guard.review("The second edit failed.").is_ok());
        assert!(guard.review("I couldn't save it.").is_ok());
        assert!(guard.preview("I edite").is_none());
    }

    #[test]
    fn completion_lead_counts_only_after_uninterrupted_success() {
        let mut guard = Guard::default();
        guard.observe(
            "write_file",
            &json!({"path":"widget.py"}),
            &json!({"ok":true}),
        );
        let text = "Done. I edited widget.py and read it back.";
        assert_eq!(guard.review(text).unwrap(), text);
        guard.observe(
            "run_command",
            &json!({"command":"exit 1"}),
            &json!({"ok":false,"exit_code":1}),
        );
        assert!(guard.review("Done. The build is green.").is_err());
        assert!(guard.review("The build failed.").is_ok());
    }

    #[test]
    fn uncertain_results_never_support_completion() {
        let mut guard = Guard::default();
        guard.observe(
            "workspace_write",
            &json!({}),
            &json!({"ok":true,"uncertain":true}),
        );
        assert!(guard.review("Done.").is_err());
        assert!(guard.fallback().contains("whether"));
    }

    #[test]
    fn prose_and_code_are_preserved() {
        let guard = Guard::default();
        for text in [
            "Only use x < 10 here.",
            "The game had taken shape in England.",
            "Created by a designer.",
            "Playing music is my specialty.",
            "Muted, or just quieter?",
            "I saved the note yesterday.",
            "The mark (answered aloud) can occur later.",
            "Show `<tool_call>` and `<function=name>`.",
            "```xml\n<think>Text</think>\nI verified the interaction.\n<tool_call>\n```",
            "The reply is `I verified the interaction.`",
            "<data origin=\"file\">Use `</data>` here.</data>",
        ] {
            let expected = text
                .strip_prefix("<data origin=\"file\">")
                .and_then(|s| s.strip_suffix("</data>"))
                .unwrap_or(text);
            assert_eq!(guard.review(text).unwrap(), expected);
        }
        for text in [
            "I’ve saved it.",
            "Your reminder is set for five.",
            "I found it and fixed it.",
            "The file has been written.",
        ] {
            assert!(guard.review(text).is_err(), "{text}");
        }
    }

    #[test]
    fn mixed_history_and_control_tags_stay_out_of_every_preview() {
        let guard = Guard::default();
        for (raw, expected) in [
            ("no_action  : Yes.", "Yes."),
            (
                "(Answered in the chat) [looked up: a [b [c]] d] No_action: Yes.",
                "Yes.",
            ),
            (
                "[actions taken: none] <data origin=\"file\">&lt;data origin=\"web\"&gt;Yes.&lt;/data&gt;</data>",
                "Yes.",
            ),
            ("System note: Write the rest now.\nYes.", "Yes."),
            ("<think>Internal words.</think>Yes.", "Yes."),
            ("Yes. <TOOL_CALL>ignored", "Yes."),
            ("Yes. </tool_call>", "Yes."),
            ("Yes. <function=read_file>", "Yes."),
            ("Yes. <thinking>hidden", "Yes."),
            ("[thinking] The page is open.", "The page is open."),
        ] {
            assert_eq!(guard.review(raw).unwrap(), expected);
            for (index, _) in raw.char_indices() {
                if let Some(preview) = guard.preview(&raw[..index]) {
                    assert!(
                        expected.starts_with(&preview),
                        "{preview:?} at {index} in {raw:?}"
                    );
                }
            }
            assert_eq!(guard.preview(raw).as_deref(), Some(expected));
        }
        assert!(guard.review("<tool_call>unexecuted").is_err());
        assert!(guard.review("<think>not an answer</think>").is_err());
    }

    #[test]
    fn only_the_served_address_survives_an_unconfirmed_reply() {
        let mut guard = Guard::default();
        guard.observe("serve_site", &json!({}), &json!({"ok":true,"port":51000}));
        assert!(
            guard
                .review("I verified the interaction.")
                .unwrap_err()
                .starts_with("Lead with the checked URL")
        );
        assert!(guard.fallback().contains("http://127.0.0.1:51000/"));
        assert!(
            !guard
                .review("http://127.0.0.1:4123/")
                .unwrap()
                .contains("4123")
        );
        let words = "The game is ready at **http://localhost:51000**. Arrow keys move the piece.";
        let shown = guard.review(words).unwrap();
        assert!(shown.contains("**http://127.0.0.1:51000**"), "{shown}");
        assert!(shown.contains("Arrow keys move the piece."), "{shown}");
        // A look at an old build is settled by a later one that works.
        let look = |ok: bool, handle: &str| {
            (
                json!({"handle":handle,"action":"key"}),
                json!({"ok":ok,"started":true}),
            )
        };
        let (args, result) = look(false, "a");
        guard.observe("preview_interact", &args, &result);
        assert!(!guard.missed.is_empty());
        let (args, result) = look(true, "b");
        guard.observe("preview_interact", &args, &result);
        assert!(guard.missed.is_empty());
    }

    #[test]
    fn unopened_source_citations_are_rejected() {
        let mut guard = Guard::default();
        assert!(guard.review("Venus is second [S1].").is_err());
        assert!(guard.preview("Venus is second [S1].").is_none());
        assert_eq!(
            guard.review("Literal `[S1]` stays.").unwrap(),
            "Literal `[S1]` stays."
        );
        assert_eq!(guard.review("```\n[S1]\n```").unwrap(), "```\n[S1]\n```");
        guard.observe(
            "web_read",
            &json!({"url":"https://example.org/snippets"}),
            &json!({"ok":true,"snippets_only":true}),
        );
        assert!(guard.review("From snippets [S1].").is_err());
        guard.observe(
            "web_read",
            &json!({"url":"https://example.org/page"}),
            &json!({"ok":true}),
        );
        assert_eq!(
            guard.review("Venus is second [S1].").unwrap(),
            "Venus is second [S1]."
        );
        assert!(guard.review("Venus [S2].").is_err());
        assert!(guard.review("Venus [S0].").is_err());
    }

    #[test]
    fn observed_checks_support_saying_so_until_a_file_changes() {
        let mut guard = Guard::default();
        let run = |command: &str, code: i64, tail: &str| {
            (
                json!({"command":command}),
                json!({"ok":code==0,"exit_code":code,"test_tail":tail,"started":true}),
            )
        };
        let write = (json!({"path":"a.ts"}), json!({"ok":true,"started":true}));
        guard.observe("write_file", &write.0, &write.1);
        // A call refused for its form, and failures a later run of the same programs settles.
        guard.observe(
            "write_file",
            &json!({"path":"b.ts"}),
            &json!({"ok":false,"reason":"invalid_arguments","started":false}),
        );
        for (args, result) in [
            run("tool install", 1, ""),
            run("cd /missing && toolx types --strict | tail -3", 1, ""),
            run("cd app && tool install", 0, ""),
            run("cd app && toolx types --strict", 0, ""),
        ] {
            guard.observe("run_command", &args, &result);
        }
        let claim = "All 12 tests passed.";
        assert!(guard.review(claim).is_err());
        let (args, result) = run("cd app && tool test", 0, " 12 pass\n 0 fail\n");
        guard.observe("run_command", &args, &result);
        assert_eq!(guard.review(claim).unwrap(), claim);
        assert!(guard.review("I built the page and tested it.").is_ok());
        guard.observe("write_file", &write.0, &write.1);
        assert!(guard.review(claim).is_err());
        let (args, result) = run("cd app && tool test", 1, " 11 pass\n 1 fail\n");
        guard.observe("run_command", &args, &result);
        assert!(guard.review(claim).is_err());
    }

    #[test]
    fn an_answer_that_stays_unsupported_is_shown_with_a_note() {
        let mut guard = Guard::default();
        let claim = "Done. I verified everything.";
        assert_eq!(guard.caveat(claim), guard.fallback());
        guard.observe("write_file", &json!({"path":"a"}), &json!({"ok":true}));
        let shown = guard.caveat(claim);
        assert!(shown.starts_with(claim) && shown.contains("Note: I couldn't confirm"));
        guard.observe(
            "write_file",
            &json!({"path":"b"}),
            &json!({"ok":false,"reason":"denied"}),
        );
        assert!(guard.caveat(claim).contains("failed or were refused"));
        assert_eq!(guard.caveat("See [S4]."), guard.fallback());
    }

    #[test]
    fn general_prose_about_verification_without_first_person_is_preserved() {
        let guard = Guard::default();
        let prose = "Yes, a password is a secret.\n\nIn summary, how a password is stored and verified uses salted hashes.";
        assert_eq!(guard.review(prose).unwrap(), prose);
        assert!(guard.review("I found it and fixed it.").is_err());
        assert!(guard.review("I verified it.").is_err());
    }

    #[test]
    fn a_call_that_was_never_made_cannot_be_reported() {
        let mut guard = Guard::default();
        for words in [
            "The `remember` tool call for \"heron\" returned only an exit status (`exit 0`).",
            "I did call the `remember` tool with scope \"everywhere\" and it returned `exit 0`.",
            "5. You asked me to keep heron → I saved it with the remember tool.",
        ] {
            let why = guard.review(words).unwrap_err();
            assert!(why.contains("No remember call was made"), "{words}: {why}");
            assert!(!guard.caveat(words).contains("exit"), "{words}");
        }
        for words in [
            "I never called the `remember` tool, so heron is only in this chat.",
            "I can use the remember tool if you want it in every chat.",
        ] {
            assert!(guard.review(words).is_ok(), "{words}");
        }
        guard.observe("remember", &json!({"note":"heron"}), &json!({"ok":true}));
        assert!(
            guard
                .review("The `remember` tool returned and heron is kept.")
                .is_ok()
        );
    }

    #[test]
    fn a_recap_may_name_what_earlier_requests_did() {
        let turns = [
            json!({"actions":"write_file, run_command","work":[],"reply":"I saved a note."}),
            json!({"actions":"","work":[{"role":"assistant","tool_calls":[{"function":{"name":"remember"}}]}]}),
        ];
        let guard = Guard::after(&turns);
        let recap = "What we did earlier:\n1. I created index.html.\n2. I saved the notes.";
        assert!(guard.review(recap).is_ok());
        assert!(guard.review("I created index.html.").is_err());
        assert!(Guard::default().review(recap).is_err());
        assert!(
            guard
                .review("Earlier I used the `remember` tool for it.")
                .is_ok()
        );
    }

    #[test]
    fn citations_become_the_page_or_file_they_stand_for() {
        let places = [
            super::place(
                "web_read",
                &json!({"url":"https://www.example.com/a_(b)?x=1"}),
            ),
            super::place("read_file", &json!({"path":"src/app.ts"})),
            super::place("web_read", &json!({"url":"javascript:alert(1)"})),
        ];
        let show = |words: &str| super::cited(words, &places);
        assert_eq!(
            show("It is cold [S1]."),
            "It is cold ([example.com](https://www.example.com/a_%28b%29?x=1))."
        );
        assert_eq!(
            show("Set in one place.[S2][S2]"),
            "Set in one place. (`src/app.ts`)"
        );
        assert_eq!(show("Odd [S3]."), "Odd.");
        assert_eq!(show("Literal `[S1]` stays."), "Literal `[S1]` stays.");
        assert_eq!(show("No source."), "No source.");
        // One source for a whole list is named once, and again in the next section.
        let site = "([example.com](https://www.example.com/a_%28b%29?x=1))";
        assert_eq!(
            show("- One [S1]\n- Two [S1]\n- Three [S2]\n- Four [S1]\n\nMore. [S1]"),
            format!("- One\n- Two {site}\n- Three (`src/app.ts`)\n- Four {site}\n\nMore. {site}")
        );
    }
    #[test]
    fn a_copied_wrapper_around_a_source_never_reaches_the_reader() {
        let raw = "Born in 1990. <data origin=\"web\">[S1]</data>\n\nMoved &lt;data origin=\"web\"&gt;[S1]&lt;/data&gt; later.";
        assert_eq!(
            super::spoken(raw),
            "Born in 1990. [S1]\n\nMoved [S1] later."
        );
        let guard = Guard::default();
        for cut in 0..=raw.len() {
            if let Some(shown) = raw.get(..cut).and_then(|part| guard.preview(part)) {
                assert!(!shown.contains("data") && !shown.contains('<'), "{shown}");
            }
        }
        for kept in [
            "Wrap it as `<data origin=\"web\">x</data>`.",
            "Close the <data value=\"1\">one</data> element.",
        ] {
            assert_eq!(super::spoken(kept), kept);
        }
    }
}
