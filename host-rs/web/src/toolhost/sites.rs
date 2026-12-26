//! The tools for sites. They only say what the server is to do, and the server gets
//! that once the request came to its end.
//!
//! What nobody but the user can open just happens. What others see changes only by the user's own words.

use std::path::Path;

use fancy_regex::{RegexBuilder, escape};
use jarvis_agent::tool::Done;
use jarvis_contracts::{Json, TEXTS};
use jarvis_gate::{
    Args, Request,
    web::{STOPPED, UNFINISHED},
};
use jarvis_settings::words::strip;
use jarvis_system::inside::Inside;
use serde_json::{Value, json};
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

use super::{
    record::{Ask, Record, site_folder},
    refused::{No, Why},
};
use crate::release;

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
const PUBLIC: &str = "public";
/// The checks of the words that ask for something.
const ASKS: [&str; 4] = ["CHANGE", "FILES", "SHELL", "COMMAND"];
/// How the server's lines on a site that did not change end, also those of earlier versions.
const OURS: [&str; 5] = [
    SAID.at("incomplete").words(),
    SAID.at("unchanged").words(),
    SAID.at("changed_since").words(),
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
    /// Others see it, before or after.
    is_public: bool,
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

    pub fn list(&self) -> Done {
        if self.rows.is_empty() {
            return Done::of(SAID.at("none_hosted").words());
        }
        let mut text = Value::from(self.rows.clone()).to_string();
        if self.rows.iter().any(|row| row["live"] == false) {
            text = format!("{text}\n{}", SAID.at("only_live").words());
        }
        Done {
            origin: "file".into(),
            ..Done::of(text)
        }
    }

    /// The site that the model names by its ID, folder, address or title.
    fn called(&self, name: &str) -> Result<&Value, No> {
        let name = strip(name);
        let folder = site_folder(name);
        let is_titled = |row: &&Value| field(row, "title").to_lowercase() == name.to_lowercase();
        let of = |is_it: &dyn Fn(&&Value) -> bool| self.rows.iter().filter(is_it).collect();
        let ways: [Vec<&Value>; 3] = [
            of(&|row| field(row, "id") == name || field(row, "url") == name),
            of(&|row| !folder.is_empty() && field(row, "path") == folder),
            of(&is_titled),
        ];
        match ways
            .iter()
            .find(|found| !found.is_empty())
            .map(Vec::as_slice)
        {
            Some([row]) => Ok(row),
            Some(_) => Err(no(SAID.at("several").words())),
            None => Err(no(SAID.at("no_such_site").words())),
        }
    }

    /// Notes a change of a site. One that others see must be what the user's own words ask for, of the site
    /// that they mean.
    pub fn change(
        &mut self,
        record: &mut Record,
        given: &Args,
        request: &Request,
        ask: Ask<'_>,
    ) -> Result<Done, No> {
        let mut args = given.clone();
        let builds = ["publish", "update"].contains(&word(given, "action"));
        if builds {
            args.insert("action".into(), "build".into());
        }
        let (args, action) = (&args, word(&args, "action"));
        let row = match word(args, "site") {
            "" => None,
            name => Some(self.called(name)?.clone()),
        };
        if row.is_none() && !builds {
            // It may be a page that nobody hosts yet, such as a saved artifact.
            return Err(no(SAID.at("not_hosted").words()));
        }
        let is_asked = !request.foreign && !matches!(&*request.noted, "timed_out" | "closed");
        if !is_asked || request.scheduled {
            return Err(no("Sites needs a direct user request."));
        }
        if !self.is_public(args, row.as_ref()) {
            return self.stage(record, args, row, false);
        }
        let scope = record.scope(ask)?;
        if scope == UNFINISHED {
            return Err(no(
                "Jarvis could not check whether the user asked for this Sites change. Say so. They can ask \
                 again.",
            ));
        }
        // Nothing of refused work is opened to others. To take a site away needs no yes.
        let held = record.work.task.get("held").to_owned();
        if !held.is_empty() && !["stop", "private"].contains(&action) {
            return Err(No::refused(held, ""));
        }
        let intent = record.work.task.get("site");
        let is_wanted = match action {
            // To open a site to everyone takes words for just that.
            "build" if is_to_open(args) => intent == PUBLIC,
            "build" => ["build", PUBLIC].contains(&intent),
            _ => intent == action,
        };
        if scope == STOPPED || !(ASKS.contains(&&*scope) && is_wanted) {
            return Err(no(SAID.at("not_asked").words()));
        }
        self.stage(record, args, row, true)
    }

    /// Whether others see the site, before or after the change.
    fn is_public(&self, args: &Args, row: Option<&Value>) -> bool {
        let action = word(args, "action");
        let path = site_folder(word(args, "folder"));
        let of_path = || {
            let mut rows = self.rows.iter();
            rows.find(|row| action == "build" && row["path"] == path)
        };
        let row = row.or_else(of_path);
        action == PUBLIC
            || action == "build" && is_to_open(args)
            || row.is_some_and(|row| row["visibility"] != "private")
    }

    fn stage(
        &mut self,
        record: &mut Record,
        args: &Args,
        row: Option<Value>,
        is_public: bool,
    ) -> Result<Done, No> {
        let action = word(args, "action");
        let mut plan = json!({"action": action});
        let row = if action == "build" {
            self.build(record, args, row, &mut plan)?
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
        self.bind(record, row, is_public, &mut plan)?;
        self.staged = Some(Staged {
            plan,
            generation: record.generation,
            words: record.work.task.get("words").into(),
            is_public,
        });
        self.asks_which = false;
        Ok(Done::of(
            "Staged. The server adds the result and link to this same reply. Describe the work and checks \
             only. Omit hosting status, internal steps and promises. Give no link: one from earlier may be dead.",
        ))
    }

    /// Plans a build of a folder as it is now. Gives the site that has its folder already.
    fn build(
        &self,
        record: &Record,
        args: &Args,
        row: Option<Value>,
        plan: &mut Value,
    ) -> Result<Option<Value>, No> {
        let given = Some(word(args, "folder")).filter(|path| !path.is_empty());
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
        if path.is_empty() || !record.work.is_inside(path) {
            return Err(no(SAID.at("folder").words()));
        }
        let build = built(&record.edits.root, path)?;
        plan["path"] = path.into();
        plan["build"] = build.into();
        let is_open = row.is_some_and(|row| row["visibility"] == PUBLIC);
        if row.is_none() || is_to_open(args) && !is_open {
            plan["visibility"] = if is_to_open(args) { PUBLIC } else { "private" }.into();
        }
        if row.is_none() {
            plan["title"] = args.get("title").cloned().unwrap_or_else(|| path.into());
        }
        Ok(row.cloned())
    }

    /// Binds a plan to the site that the words mean, or to a new one.
    fn bind(
        &mut self,
        record: &Record,
        row: Option<Value>,
        is_public: bool,
        plan: &mut Value,
    ) -> Result<(), No> {
        let words = record.work.task.get("words");
        let is_meant = match &row {
            _ if !is_public => true,
            Some(row) => {
                let action = plan["action"].as_str().unwrap_or_default();
                let opens = action == "build" && plan["visibility"] == PUBLIC;
                self.meant(record, if opens { PUBLIC } else { action }, words) == [row]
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
                let is_open = plan["visibility"] == PUBLIC;
                let is_known = has_name(words, path) || record.changed_output(path);
                // The chat's own site that went offline is hosted again as it is.
                if is_open && !is_known && !self.is_gone() {
                    return Err(no("Choose the new site's output folder."));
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
        let is_public = action == PUBLIC;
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

    /// The change. One that others see stands only for the words it was asked for with, and for the very files
    /// that were there. What only the user can open is hosted as it is now.
    fn finished(&self, record: &Record) -> Option<Value> {
        let staged = self.staged.as_ref()?;
        let mut plan = staged.plan.clone();
        let is_build = plan["action"] == "build";
        let build = is_build.then(|| built(&record.edits.root, field(&plan, "path")).ok());
        if !staged.is_public {
            if let Some(build) = build {
                plan["build"] = build?.into();
            }
            return Some(plan);
        }
        let is_same = staged.generation == record.generation
            && staged.words == record.work.task.get("words")
            && build.is_none_or(|build| build.is_some_and(|build| plan["build"] == build));
        is_same.then_some(plan)
    }

    /// The reply with what is to be said of the sites, and the change that the server is to make.
    pub fn deliver(&self, record: &Record, reply: String) -> (String, Option<Value>) {
        if self.staged.is_none() {
            // Whatever the reply claims.
            let unchanged = || format!("{}\n\n{reply}", SAID.at("unchanged").words());
            return (if self.asks_which { unchanged() } else { reply }, None);
        }
        let reply = without_ours(&reply);
        match self.finished(record) {
            Some(plan) => (reply, Some(plan)),
            None => {
                let words = SAID.at("changed_since").words();
                (format!("{reply}\n\n{words}"), None)
            }
        }
    }
}

/// Whether a build is to be open to everyone.
fn is_to_open(args: &Args) -> bool {
    word(args, "visibility") == PUBLIC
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
