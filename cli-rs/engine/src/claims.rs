//! Cleans the words of an answer. One that is said aloud is also checked against the tools that ran:
//! whoever only hears it sees no list of what was done. A typed one is the model's own word, unless it
//! tells of something done and nothing ran at all.
use regex::Regex;
use serde_json::{Value, json};
use std::{
    collections::{BTreeSet, HashSet},
    sync::LazyLock,
};

macro_rules! pattern {
    ($source:expr) => {{
        static RE: LazyLock<Regex> = LazyLock::new(|| Regex::new($source).expect("answer pattern"));
        &*RE
    }};
}

mod deeds;
#[cfg(test)]
mod deeds_tests;
mod spoken;
#[cfg(test)]
mod tests;

use deeds::claimed_deeds;
pub use spoken::spoken;
use spoken::visible;

#[derive(Default, serde::Serialize, serde::Deserialize)]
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
    /// Actions that worked, and those of which it is not known, as a correction names them.
    #[serde(default)]
    done: BTreeSet<String>,
    #[serde(default)]
    unknown: BTreeSet<String>,
    port: Option<u16>,
    /// The newest test run reported passes and no failures, and no file changed after it.
    tested: bool,
    /// A build or check exited with 0, and no file changed after it.
    built: bool,
    /// The page was opened in a browser and answered.
    watched: bool,
    /// Tools that acted, and those that were tried to, by name.
    #[serde(default)]
    won: BTreeSet<String>,
    #[serde(default)]
    lost: BTreeSet<String>,
    #[serde(skip)]
    pub given: crate::Given,
    /// Answers are in another language, and say this of an action that did not go through.
    #[serde(skip)]
    pub status: Option<crate::Status>,
    /// The answer is read next to the steps that led to it, so what it says of them is not doubted.
    #[serde(skip)]
    pub typed: bool,
}

const SCOPE: &str = "Report what the runner observed and what remains unchecked. Use exact measurements and exit codes. Avoid general verification claims.";
const NOTHING_RAN: &str = "No action has run in this request. If the user asked for one, call the tool now and answer after its result. If you mean earlier requests, say so with the word earlier. Otherwise do not say it is done.";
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
        let Some(spec) = self.given.lookup(name).cloned() else {
            return;
        };
        self.called.insert(name.to_owned());
        let defined = self.given.defined(name).is_some();
        if !defined
            && matches!(
                name,
                "no_action" | "todo_write" | "use_tools" | "read_guide"
            )
        {
            return;
        }
        let kind = self.given.kind(name);
        let ok = result["ok"] == true
            && result["uncertain"] != true
            && (kind != "run_command"
                || result["exit_code"] == 0
                // It goes on in the background, as it was asked to.
                || result["task"].is_string());
        self.worked |= ok;
        if matches!(kind, "read_file" | "web_read" | "reddit_read")
            && ok
            && result["snippets_only"] != true
        {
            self.sources += 1;
        }
        // A search can open its first results as well.
        if kind == "web_search" && ok {
            self.sources += result["read"].as_u64().unwrap_or(0) as usize;
        }
        // A tool of the other side in the group `preview` looks at a page as well.
        let page = if defined {
            spec["group"] == "preview"
        } else {
            name.starts_with("preview_")
        };
        if spec["effect"] != true && name != "preview_inspect" && !page {
            return;
        }
        // A successful retry can resolve that failure, never a failure on another target.
        let target = ["path", "output", "command", "handle", "id"]
            .iter()
            .find_map(|key| args[*key].as_str())
            .unwrap_or_default();
        // Each look at a preview gets a new handle, so any later one that works settles it.
        let attempt = if page {
            ("preview".to_owned(), String::new())
        } else {
            (name.to_owned(), target.to_owned())
        };
        let early = !ok && refused_early(result);
        // What failed or was cut off may still have written some of it. The tests of a command
        // that writes as well come after that.
        if self.given.writes(name) && !early && (ok || result["started"] != false) {
            self.tested = false;
            self.built = false;
            self.watched = false;
        }
        if kind == "run_command" && result["exit_code"].is_i64() {
            if let Some(counts) = result["test_tail"].as_str().and_then(crate::test_summary) {
                self.tested = ok && all_passed(&counts);
            }
            if pattern!(r"(?i)\b(?:build|check|tsc|lint|clippy|typecheck)\b").is_match(target) {
                self.built = ok;
            }
        }
        if page && name != "preview_close" {
            self.watched = ok;
        }
        if early {
            return; // It never ran. A corrected call is a new attempt.
        }
        if ok {
            if kind == "run_command" {
                let ran = programs(target);
                self.missed.retain(|(op, command)| {
                    let failed = programs(command);
                    op != "run_command" || failed.is_empty() || !failed.is_subset(&ran)
                });
            }
            if spec["effect"] == true {
                self.wins += 1;
                self.done.insert(action(&attempt));
            }
            self.missed.remove(&attempt);
            self.unknown.remove(&action(&attempt));
            if kind == "serve_site" {
                self.port = result["port"]
                    .as_u64()
                    .and_then(|p| u16::try_from(p).ok())
                    .filter(|p| *p > 0);
            }
        } else {
            if result["uncertain"] == true {
                self.uncertain = true;
                self.unknown.insert(action(&attempt));
            }
            self.missed.insert(attempt);
        }
    }

    /// Count an action that was tried, also one that was refused.
    pub fn tried(&mut self, name: &str, result: &Value) {
        if result["ok"] == true && result["uncertain"] != true {
            self.won.insert(name.to_owned());
        } else {
            self.lost.insert(name.to_owned());
        }
    }

    /// What an answer in another language has to say of the actions, whatever it claims.
    fn standing(&self) -> Option<&str> {
        let lines = self.status.as_ref()?;
        if self.uncertain {
            Some(&lines.maybe)
        } else if self.lost.is_subset(&self.won) {
            None
        } else if self.won.is_empty() {
            Some(&lines.undone)
        } else {
            Some(&lines.not_all)
        }
    }

    /// What was seen of the work, for whoever decides on it without the model's own words.
    pub fn seen(&self) -> Value {
        let mut failed: Vec<_> = self
            .missed
            .iter()
            .map(|(name, target)| json!({"name":name,"target":crate::redacted(target)}))
            .collect();
        failed.sort_by_key(Value::to_string);
        json!({"tested":self.tested,"built":self.built,"previewed":self.watched,
            "uncertain":self.uncertain,"failed":failed})
    }

    pub fn review(&self, reply: &str) -> Result<String, String> {
        let words = visible(reply, false);
        if self.status.is_none() || self.won.is_empty() || self.uncertain {
            self.check(&words)?;
        }
        let words = self.with_site(words);
        Ok(match self.standing() {
            Some(line) => format!("{words} {line}"),
            None => words,
        })
    }

    /// The answer after two corrections: the model's own words, with what they could not show.
    /// Words about work that never happened are not repeated.
    pub fn caveat(&self, reply: &str) -> String {
        if let Some(lines) = &self.status {
            let line = if self.uncertain {
                &lines.maybe
            } else {
                &lines.undone
            };
            return line.clone();
        }
        let words = visible(reply, false);
        if self.typed && !words.is_empty() {
            return self.with_site(words);
        }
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

    /// Whether something was done and nothing went wrong.
    pub fn went_well(&self) -> bool {
        self.wins > 0 && self.port.is_none() && !self.uncertain && self.missed.is_empty()
    }

    /// What to say when something was done and the model has no words for it. None when nothing was.
    pub fn wordless(&self) -> Option<String> {
        if self.port.is_some() || self.uncertain {
            Some(self.fallback())
        } else if !self.missed.is_empty() {
            Some("Some actions failed or were refused, so part of this may be unfinished.".into())
        } else {
            (self.wins > 0).then(|| "Done.".into())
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

    /// Whether these first sentences of an answer can stand, whatever follows them.
    pub(crate) fn speakable(&self, words: &str) -> bool {
        self.port.is_none() && self.check(words).is_ok()
    }
    /// Whether words tell of something done.
    pub(crate) fn claims(&self, words: &str) -> bool {
        claimed_deeds(words, self.worked) > 0
    }

    /// A line the model wrote about its work, as it can be said aloud while a call runs, or why not.
    pub(crate) fn sayable(&self, line: &str) -> Result<String, &'static str> {
        const MOST: usize = jarvis_contracts::LIMITS
            .at("progress_line")
            .at("characters")
            .whole();
        // Read out, these would be a page's text, not the model's.
        let not_said = pattern!(r"(?i)https?://|www\.|[<>{}\[\]`]");
        let line = pattern!(r"[\p{C}\p{Z}]").replace_all(line, " ");
        let mut line = line.split_whitespace().collect::<Vec<_>>().join(" ");
        if let Some((most, _)) = line.char_indices().nth(MOST) {
            // Only its whole sentences that fit.
            line.truncate(most);
            line.push(' ');
            let mut end = 0;
            while let Some(next) = crate::sentences::sentence_end(&line, end) {
                end = next;
            }
            line.truncate(line[..end].trim_end().len());
            if line.is_empty() {
                return Err("too long");
            }
        }
        if not_said.is_match(&line) || visible(&line, false) != line {
            return Err("an address or markup");
        }
        if claimed_deeds(&line, false) > self.wins {
            return Err("claims a deed");
        }
        Ok(line)
    }

    /// A preview is replaceable. Wait for final review when a checked URL must lead the reply.
    pub fn preview(&self, draft: &str) -> Option<String> {
        if self.port.is_some() {
            return None;
        }
        let mut words = visible(draft, true);
        // Never stream the first half of an unsupported report after a refusal.
        if !self.typed && (self.uncertain || !self.missed.is_empty()) {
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
            .find(|name| !self.called.contains(name) && self.given.acts(name))
    }

    /// What to tell the model of an answer that claims more than the actions which worked.
    fn unresolved(&self) -> String {
        let failed: BTreeSet<_> = self.missed.iter().map(action).collect();
        let failed: BTreeSet<_> = failed.difference(&self.unknown).cloned().collect();
        let mut said = vec![];
        if self.uncertain {
            let names = if self.unknown.is_empty() {
                String::new()
            } else {
                format!(": {}", listed(&self.unknown))
            };
            said.push(format!("An action in this request may or may not have gone through, so what it did is unknown{names}. Tell the user plainly that it may or may not have worked. Don't say it was done, and don't say that nothing changed."));
        }
        if !failed.is_empty() {
            said.push(format!(
                "These actions did not succeed in this request: {}.",
                listed(&failed)
            ));
        }
        if !self.done.is_empty() {
            said.push(format!("Only these did: {}.", listed(&self.done)));
        }
        if !failed.is_empty() {
            said.push(if self.done.is_empty() && !self.uncertain {
                "Say plainly what went wrong, without saying that anything was done.".into()
            } else {
                "Say plainly which did not work, without saying that they were done.".into()
            });
        }
        said.join(" ")
    }

    fn check(&self, words: &str) -> Result<(), String> {
        if words.is_empty() {
            return Err(
                "Give the answer in plain text. Omit internal notes, reasoning and tool calls."
                    .into(),
            );
        }
        let prose = code().replace_all(words, "`code`");
        if self.typed {
            let report = report_of(&prose);
            let idle = !self.worked && self.missed.is_empty() && !self.uncertain;
            return if idle && claimed_deeds(&report, false) > 0 && !self.recap(&report) {
                Err(NOTHING_RAN.into())
            } else {
                Ok(())
            };
        }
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
            return Err(self.unresolved());
        }
        let recap = if self.recap(&report) { self.earlier } else { 0 };
        if deeds > self.wins + recap {
            return Err(if self.wins == 0 && self.worked {
                "The tools you called in this request only look things up, so nothing has changed. If the user asked for an action, call the tool now and answer after its result. If you mean earlier requests, say so with the word earlier. Otherwise do not say it is done."
            } else if self.wins == 0 {
                NOTHING_RAN
            } else {
                "The successful actions do not support that report. State only what the tool results show, including anything left undone."
            }
            .into());
        }
        Ok(())
    }
}

/// A tool and what it acted on, for a correction. The model wrote both, but the target can hold
/// words of a page, so it stays short, on one line and in quotes.
fn action((name, target): &(String, String)) -> String {
    const MOST: usize = 60;
    let target = crate::redacted(target).replace(['"', '<', '>'], "'");
    let target = target.split_whitespace().collect::<Vec<_>>().join(" ");
    if target.is_empty() {
        return name.clone();
    }
    let short: String = target.chars().take(MOST).collect();
    let more = if short.len() < target.len() {
        "…"
    } else {
        ""
    };
    format!("{name} \"{short}{more}\"")
}
fn listed(actions: &BTreeSet<String>) -> String {
    const MOST: usize = 8;
    let names: Vec<_> = actions.iter().take(MOST).cloned().collect();
    let names = names.join(", ");
    match actions.len().saturating_sub(MOST) {
        0 => names,
        more => format!("{names} and {more} more"),
    }
}

/// The words for the user in an answer that is still being written.
pub(crate) fn growing(raw: &str) -> String {
    visible(raw, true)
}

/// An answer without the labels of its sources.
pub(crate) fn unlabelled(words: &str) -> String {
    pattern!(r"[ \t]*\[S\d+\](?:[ \t,]*\[S\d+\])*")
        .replace_all(words, "")
        .into_owned()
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
    let link = crate::redacted(page.as_str())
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
            Some(
                "invalid_arguments"
                    | "invalid"
                    | "review"
                    | "stale"
                    | "duplicate"
                    | "read_required"
            )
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
