//! The tool for sites. It only says what the server is to do, and the server gets
//! that once the request came to its end.

use std::path::Path;

use fancy_regex::{RegexBuilder, escape};
use jarvis_agent::tool::Done;
use jarvis_contracts::{Json, TEXTS};
use jarvis_gate::{
    Args, Request,
    web::{STOPPED, UNFINISHED},
};
use jarvis_system::inside::Inside;
use serde_json::{Value, json};
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

use super::{
    record::{Ask, Record, site_folder},
    refused::{No, Why},
};
use crate::{api::sites::VISIBILITY, release};

const SAID: Json = TEXTS.at("site_check");
const CHECK: Json = Json::new(include_str!("../../../../contracts/gate.json"))
    .at("web")
    .at("tool");
/// How the check says that the words only point at a site, name one, or want another made.
const MEANT: [&str; 3] = CHECK
    .at("function")
    .at("parameters")
    .at("properties")
    .at("site_meant")
    .at("enum")
    .list();
const POINTS: &str = MEANT[0];
const NEW: &str = MEANT[2];
/// The checks of the words that let files change.
const CHANGES: [&str; 3] = ["CHANGE", "FILES", "SHELL"];
/// What the server says at the end of a reply whose site did not change.
const UNVERIFIED: &str = "Sites made no change. Completion was not verified.";
/// How its lines on that end.
const OURS: [&str; 3] = [
    "Sites made no change.",
    "Final verification is incomplete.",
    "Completion was not verified.",
];
/// What the user may have around the words by which they mean a site.
const QUOTES: [char; 8] = ['"', '\'', '“', '”', '„', '«', '»', ' '];

fn no(text: &'static str) -> No {
    No::refused(text, "")
}

/// What the server is to do, and the words that it was asked for with.
struct Staged {
    plan: Value,
    generation: u64,
    words: String,
    intent: String,
    /// The words ask for it. Else only the user can open what it makes.
    is_asked: bool,
    /// How many checks there were.
    sequence: u64,
}

/// The sites of an account as they were when the request began, and at most one change of them.
pub struct Sites {
    rows: Vec<Value>,
    /// The address of the site that the chat's latest replies gave.
    chat_site: String,
    /// The chat has worked on something since.
    went_on: bool,
    /// The words do not say which site is meant.
    asks_which: bool,
    staged: Option<Staged>,
}

fn field<'a>(row: &'a Value, name: &str) -> &'a str {
    row[name].as_str().unwrap_or_default()
}

fn word<'a>(args: &'a Args, name: &str) -> &'a str {
    args.get(name).and_then(Value::as_str).unwrap_or_default()
}

/// Whether the words have a name as a whole, never as a piece of another or of a path.
fn has_name(words: &str, name: &str) -> bool {
    if name.is_empty() {
        return false;
    }
    let pattern = format!(
        r"(?i)(?<![\p{{L}}\p{{N}}_./-]){}(?![\p{{L}}\p{{N}}_/-]|\.[\p{{L}}\p{{N}}_])",
        escape(name)
    );
    let found = RegexBuilder::new(&pattern)
        .backtrack_limit(usize::MAX)
        .build();
    found.is_ok_and(|found| found.is_match(words).unwrap_or(false))
}

/// Whether the words name a site by its folder. One that is called like an ordinary word, as `site`, has to
/// be written as a path: "take my recipe site offline" is not about it.
fn has_folder(words: &str, path: &str) -> bool {
    let is_letter = |letter: char| letter.general_category_group() == GeneralCategoryGroup::Letter;
    let whole = format!("/workspace/{path}");
    if path.is_empty() || !path.chars().all(is_letter) {
        return has_name(words, path) || has_name(words, &whole);
    }
    let written = [whole, format!("./{path}"), format!("{path}/")];
    written.iter().any(|written| has_name(words, written))
}

/// The reply without lines that only this server says of a site. The model finds them under its earlier
/// replies in the chat and may write them again, also of a site that goes online now.
fn without_ours(reply: &str) -> String {
    let is_ours = |line: &&str| OURS.iter().any(|ours| line.trim_end().ends_with(ours));
    let lines: Vec<_> = reply.lines().collect();
    if !lines.iter().any(is_ours) {
        return reply.to_owned();
    }
    let kept: Vec<_> = lines.into_iter().filter(|line| !is_ours(line)).collect();
    kept.join("\n").trim_end().to_owned()
}

/// Whether a reply ends with a question, or with one and its choices.
fn asks_back(reply: &str) -> bool {
    let is_choice = |line: &&str| {
        let number = line.trim_start_matches(|digit: char| digit.is_ascii_digit());
        let digits = line.len() - number.len();
        let rest = match digits {
            0 => line.strip_prefix(['-', '*', '•']),
            1 | 2 => number.strip_prefix(['.', ')']),
            _ => None,
        };
        rest.is_some_and(|rest| rest.starts_with(char::is_whitespace))
    };
    let lines = reply.lines().map(str::trim).filter(|line| !line.is_empty());
    let last = lines.rev().find(|line| !is_choice(line));
    last.is_some_and(|line| line.trim_end_matches(['*', '_', ' ']).ends_with('?'))
}

impl Sites {
    pub fn new(rows: Vec<Value>, chat_site: String, went_on: bool) -> Self {
        Self {
            rows,
            chat_site,
            went_on,
            asks_which: false,
            staged: None,
        }
    }

    /// Lists the sites, shows one, or notes a change of one. The change must be what the user's own words
    /// ask for, of the site that they mean.
    pub fn run(
        &mut self,
        record: &mut Record,
        args: &Args,
        request: &Request,
        ask: Ask<'_>,
    ) -> Result<Done, No> {
        let action = word(args, "action");
        if action == "list" {
            let mut text = Value::from(self.rows.clone()).to_string();
            if self.rows.is_empty() {
                text = SAID.at("none_hosted").words().into();
            } else if self.rows.iter().any(|row| row["live"] == false) {
                text = format!("{text}\n{}", SAID.at("only_live").words());
            }
            let done = Done::of(text);
            let origin = if self.rows.is_empty() {
                done.origin.clone()
            } else {
                "file".into()
            };
            return Ok(Done { origin, ..done });
        }
        let id = args.get("id");
        let row = self.rows.iter().find(|row| Some(&row["id"]) == id).cloned();
        if row.is_none() && (action != "build" || id.is_some()) {
            // Without an ID it is a page that nobody hosts yet, such as a saved artifact.
            let why = if id.is_none() && action != "inspect" {
                "not_hosted"
            } else {
                "no_such_id"
            };
            return Err(no(SAID.at(why).words()));
        }
        if let Some(row) = row.as_ref().filter(|_| action == "inspect") {
            return Ok(Done {
                origin: "file".into(),
                ..Done::of(row.to_string())
            });
        }
        let is_asked = !request.foreign && !matches!(&*request.noted, "timed_out" | "closed");
        if !is_asked || request.scheduled {
            return Err(no("Sites needs a direct user request."));
        }
        let scope = record.scope(ask)?;
        let is_own = action == "build" && self.is_own_build(record, args, row.as_ref());
        if scope == UNFINISHED && !is_own {
            return Err(no(
                "Jarvis could not check whether the user asked for this Sites change. Say so. They can ask \
                 again.",
            ));
        }
        let intent = record.work.task.get("site").to_owned();
        // What is hosted lies outside the workspace: only a build needs the right to change files.
        let is_allowed = CHANGES.contains(&&*scope) || (scope == "COMMAND" && action != "build");
        let is_wanted = intent == action || (action == "build" && VISIBILITY.contains(&&*intent));
        let is_asked = is_allowed && is_wanted;
        if scope == STOPPED || !(is_own || is_asked) {
            return Err(no(SAID.at("not_asked").words()));
        }
        self.stage(record, args, row, intent, is_asked)
    }

    /// Whether a build is one that nobody but the user can open: it takes no wish of theirs, as little as a
    /// file in their folder does.
    fn is_own_build(&self, record: &Record, args: &Args, row: Option<&Value>) -> bool {
        let path = site_folder(word(args, "path"));
        let row = row.or_else(|| self.rows.iter().find(|row| row["path"] == path));
        !record.work.task.is("no_changes") && row.is_none_or(|row| row["visibility"] == "private")
    }

    fn stage(
        &mut self,
        record: &mut Record,
        args: &Args,
        row: Option<Value>,
        intent: String,
        is_asked: bool,
    ) -> Result<Done, No> {
        let action = word(args, "action");
        let mut plan = json!({"action": action});
        let row = if action == "build" {
            let is_public = is_asked && intent == "public";
            let row = self.build(record, args, row, is_public, &mut plan)?;
            let is_shown = |row: &Value| row["visibility"] != "private";
            if intent == "private" && row.as_ref().is_some_and(is_shown) {
                // Words that make a site private build nothing that others see.
                return Err(no(SAID.at("not_asked").words()));
            }
            row
        } else {
            if action == "rename" {
                if word(args, "title").is_empty() {
                    return Err(no("Supply the requested title."));
                }
                plan["title"] = args["title"].clone();
            }
            row
        };
        let has_term = matches!(action, "build" | "resume");
        if let Some(hours) = args.get("ttl_hours").filter(|_| has_term) {
            plan["ttl_hours"] = hours.clone();
        }
        self.bind(record, row, &mut plan)?;
        self.staged = Some(Staged {
            plan,
            generation: record.generation,
            words: record.work.task.get("words").into(),
            intent,
            is_asked,
            sequence: record.sequence,
        });
        self.asks_which = false;
        Ok(Done::of(
            "Staged. The server adds the result and link to this same reply. Describe the work and checks \
             only. Omit hosting status, internal steps and promises. Give no link: one from earlier may be dead.",
        ))
    }

    /// Plans a build of what was looked at last. Gives the site that has its folder already.
    fn build(
        &self,
        record: &Record,
        args: &Args,
        row: Option<Value>,
        is_public: bool,
        plan: &mut Value,
    ) -> Result<Option<Value>, No> {
        let given = Some(word(args, "path")).filter(|path| !path.is_empty());
        let of_row = row.as_ref().map(|row| field(row, "path"));
        let path = site_folder(given.or(of_row).unwrap_or_default());
        if of_row.is_some_and(|of_row| of_row != path) {
            return Err(no("Use the site's own output folder."));
        }
        if Path::new(path)
            .extension()
            .is_some_and(|kind| kind == "html")
        {
            return Err(no(SAID.at("one_page").words()));
        }
        let row = self.rows.iter().find(|row| row["path"] == path);
        if path.is_empty() || !record.work.in_project(path) || !record.is_ready(path) {
            return Err(no(
                "Open the final build with browser_preview and resolve failed checks first.",
            ));
        }
        let build = built(&record.edits.root, path)?;
        if record.preview_content.is_empty() {
            return Err(no("Fix preview errors and check the final build again."));
        }
        if !record.is_ready(path) || record.preview_content != build {
            return Err(no("The output changed. Reopen the final build."));
        }
        plan["path"] = path.into();
        plan["build"] = build.into();
        if row.is_none() {
            plan["visibility"] = if is_public { "public" } else { "private" }.into();
            plan["title"] = args.get("title").cloned().unwrap_or_else(|| path.into());
        }
        Ok(row.cloned())
    }

    /// Binds a plan to the site that the words mean, or to a new one.
    fn bind(&mut self, record: &Record, row: Option<Value>, plan: &mut Value) -> Result<(), No> {
        let words = record.work.task.get("words");
        let is_meant = match &row {
            Some(row) => {
                let action = plan["action"].as_str().unwrap_or_default();
                // An update that only the user can see needs no name, unless they name another site.
                let is_own = action == "build" && row["visibility"] == "private";
                self.meant(record, action, words) == [row]
                    || is_own && self.told_in(words).iter().all(|told| *told == row)
            }
            None => self.told_in(words).is_empty() || record.work.task.get("site_meant") == NEW,
        };
        if !is_meant {
            self.asks_which = true;
            return Err(no(SAID.at("which").words()));
        }
        match row {
            Some(row) => {
                plan["id"] = row["id"].clone();
                plan["revision"] = row["revision"].clone();
            }
            None => {
                let path = field(plan, "path");
                let is_open = plan["visibility"] == "public";
                let is_known = has_name(words, path) || record.changed_output(path);
                // The chat's own site that went offline is hosted again as it is.
                if is_open && !is_known && !self.is_gone() {
                    return Err(no("Choose the new site's verified output folder."));
                }
            }
        }
        Ok(())
    }

    // --- which site is meant --------------------------------------------------------------------

    /// Whether the site that the chat delivered last is not there any more.
    fn is_gone(&self) -> bool {
        let is_there = |row: &Value| field(row, "url") == self.chat_site;
        !self.chat_site.is_empty() && !self.rows.iter().any(is_there)
    }

    fn is_named(row: &Value, words: &str) -> bool {
        let names = ["id", "title", "url"].map(|name| field(row, name));
        names.iter().any(|name| has_name(words, name)) || has_folder(words, field(row, "path"))
    }

    /// The sites that the words name by ID, title, address or folder.
    fn named_in(&self, words: &str) -> Vec<&Value> {
        let rows = self.rows.iter();
        rows.filter(|row| Self::is_named(row, words)).collect()
    }

    /// Those, and any whose folder is called like an ordinary word in the words.
    fn told_in(&self, words: &str) -> Vec<&Value> {
        let is_told =
            |row: &&Value| Self::is_named(row, words) || has_name(words, field(row, "path"));
        self.rows.iter().filter(is_told).collect()
    }

    fn meant(&self, record: &Record, action: &str, words: &str) -> Vec<&Value> {
        let task = &record.work.task;
        let (named, meant) = (self.named_in(words), task.get("site_meant"));
        if meant == NEW && action != "build" {
            return Vec::new();
        }
        // An answer may be a name alone.
        if meant != POINTS || (!named.is_empty() && !task.get("constraints").is_empty()) {
            return named;
        }
        // Where words only point, a name in them is an ordinary word, like that of a folder "site".
        let (pointed, told) = (self.pointed(record, action), self.told_in(words));
        if told.is_empty() || told == pointed {
            pointed
        } else {
            Vec::new()
        }
    }

    fn pointed(&self, record: &Record, action: &str) -> Vec<&Value> {
        let task = &record.work.task;
        // Without a word of the user's for it, the check did not find how they mean it.
        let said = task.get("site_words").trim_matches(QUOTES);
        if said.is_empty() || !jarvis_gate::web::instruction_text(task.get("words")).contains(said)
        {
            return Vec::new();
        }
        // What the request goes on with.
        let before = self.named_in(task.get("constraints"));
        if !before.is_empty() {
            return before;
        }
        let is_public = action == "public";
        if !self.chat_site.is_empty() {
            let of_chat = |row: &&Value| field(row, "url") == self.chat_site;
            let of_chat: Vec<_> = self.rows.iter().filter(of_chat).collect();
            let is_beside = |row: &&Value| record.looked_beside(field(row, "path"));
            // What was made since, here or in the chat, may be what everybody is to see.
            if is_public && (self.went_on || of_chat.iter().any(is_beside)) {
                return Vec::new();
            }
            return of_chat;
        }
        // "It" may also be something the chat has not hosted, which must not open another site.
        if !is_public && self.rows.len() == 1 {
            return self.rows.iter().collect();
        }
        Vec::new()
    }

    // --- the end of the request -----------------------------------------------------------------

    /// The change, unless something came in between: edits, failed checks, or other words.
    fn finished(&self, record: &Record) -> Option<&Value> {
        let staged = self.staged.as_ref()?;
        let task = &record.work.task;
        let is_same = staged.generation == record.generation
            && staged.words == task.get("words")
            && staged.intent == task.get("site")
            && staged.sequence == record.sequence;
        let is_open = record.is_pending || !record.edits.reviews.is_empty();
        let is_build = staged.plan["action"] == "build";
        let holds = is_same && !is_open;
        (holds && (!is_build || record.is_ready(field(&staged.plan, "path"))))
            .then_some(&staged.plan)
    }

    /// The reply with what is to be said of the sites, and the change that the server is to make. A build is
    /// hosted only when `verify` says that the reply is of finished work.
    pub fn deliver(
        &self,
        record: &Record,
        reply: String,
        verify: &mut dyn FnMut(&str) -> bool,
    ) -> (String, Option<Value>) {
        let intent = record.work.task.get("site");
        if self.staged.is_none() {
            let wants_one = matches!(intent, "build" | "public");
            if self.asks_which && (!wants_one || asks_back(&reply)) {
                // Whatever the reply claims.
                return (format!("{}\n\n{reply}", SAID.at("unchanged").words()), None);
            }
            if !wants_one {
                return (reply, None);
            }
        }
        let reply = without_ours(&reply);
        let plan = self.finished(record);
        // A build that was not asked for needs no word of the check on sites.
        let is_known = !intent.is_empty() || self.staged.as_ref().is_some_and(|it| !it.is_asked);
        let plan = plan.filter(|_| record.is_complete && is_known);
        let Some(plan) = plan else {
            return (
                format!("{reply}\n\n{}", SAID.at("incomplete").words()),
                None,
            );
        };
        if plan["action"] == "build" && !verify(&reply) {
            return (format!("{reply}\n\n{UNVERIFIED}"), None);
        }
        (reply, Some(plan.clone()))
    }
}

/// What tells the files of a site from others, or why they make none.
fn built(root: &Path, path: &str) -> Result<String, No> {
    let files = Inside::root(root).map_err(|_| release::text("unavailable").into());
    let files = files.and_then(|root| release::collect(&root, path, &|| false));
    let files = files.map_err(|why| No::new(Why::Refused, why, ""))?;
    Ok(release::fingerprint(&files))
}

#[cfg(test)]
mod tests;
