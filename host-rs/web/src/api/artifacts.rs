//! The saved artifacts of an account's workspace and how each is shared: `webchat/artifact_api.py`
//! in Rust. What is done to their files is in `files`.

use http::StatusCode;
use jarvis_contracts::artifacts::{
    CATEGORIES, KINDS, LARGEST, MADE, extension, is_path, kind, slug,
};
use serde_json::{Map, Value, json};
use unicode_normalization::UnicodeNormalization as _;

use super::{
    AfterChange as _, Answer, Api, Asked, Halt, Said,
    files::{
        Access, CREATING, REVISION_MISSING, SAVING_ARTIFACT, UNAVAILABLE, changed, contract,
        is_true, no, shown,
    },
};
use crate::{
    query::Query,
    store::{
        access::Identity,
        artifacts::{Mode, Share, Sharing},
        hex,
        inside::Inside,
        sha256,
    },
    words::{Patterns, strip},
    workspace::{self, Wrong, change, download},
};

const MOST_FIELDS: usize = 4;
const MOST_PEOPLE: usize = jarvis_contracts::LIMITS.at("artifact").at("people").whole();
/// What the page is told, from `contracts/texts.json`.
pub(super) const fn text(name: &str) -> &'static str {
    jarvis_contracts::TEXTS.at("artifacts").at(name).words()
}

/// A refusal of what was asked.
fn bad(name: &str) -> Said {
    no((400, text(name)))
}

/// The person an entry of a list names, as it is kept, or what is wrong with it.
fn person(patterns: &Patterns, entry: &Value) -> Result<(&'static str, String), Said> {
    let field = |name| entry.get(name).and_then(Value::as_str);
    let (Some(provider), Some(target)) = (field("provider"), field("target")) else {
        return Err(bad("entry"));
    };
    match provider {
        "google" => match patterns.email(target) {
            Some(address) => Ok(("google", address)),
            None => Err(bad("google")),
        },
        "discord" if patterns.is_discord(strip(target)) => {
            Ok(("discord", strip(target).to_owned()))
        }
        "discord" => Err(bad("discord")),
        _ => Err(bad("provider")),
    }
}

/// A field that may be missing, `Err` when it is something else than text.
fn maybe<'a>(asked: &'a Asked<'_>, name: &str) -> Result<Option<&'a str>, ()> {
    match asked.body.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(words)) => Ok(Some(words)),
        Some(_) => Err(()),
    }
}

impl Api {
    /// What an artifact is and what is sent of it, for the `text` just read there: only a page that
    /// our code builds is one, and it is built anew. So nothing in the file is trusted, and what the
    /// page was made from stays with its owner. Any other HTML is code, unless it is from before.
    pub(super) fn as_shown(
        &self,
        root: &Inside,
        path: &str,
        text: String,
    ) -> anyhow::Result<(&'static str, String)> {
        let kind = kind(path);
        if kind != "html" {
            return Ok((kind, text));
        }
        if let Ok(page) = jarvis_reports::shown(&text) {
            return Ok((kind, page));
        }
        // Its time is taken after its text: a file put there in between is later, never earlier.
        let since = self.artifacts.since()?;
        let is_earlier = download::changed(root, path).is_ok_and(|changed| changed < since);
        Ok((if is_earlier { kind } else { "code" }, text))
    }

    fn kind(&self, root: &Inside, path: &str) -> anyhow::Result<&'static str> {
        let kind = kind(path);
        if kind != "html" {
            return Ok(kind);
        }
        let text = download::whole(root, path, LARGEST, None).map(String::from_utf8);
        let Ok(Ok(text)) = text else {
            return Ok("code");
        };
        Ok(self.as_shown(root, path, text)?.0)
    }

    /// A file and what it is as an artifact. It never fails: what was done to the file is done.
    fn with_share(&self, mut file: Map<String, Value>, share: &Share) -> Map<String, Value> {
        let found = match self.workspace(&share.profile, false) {
            Ok((Access::Folder(root, _), _)) => self.kind(&root, &share.path).ok(),
            _ => None,
        };
        let kind = found.unwrap_or_else(|| kind(&share.path));
        file.insert("kind".to_owned(), kind.into());
        file.insert("share".to_owned(), share.entry());
        file
    }

    /// The artifacts in each folder for them, with how they are shared.
    pub(super) fn artifacts(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        if !self.has_workspaces()? {
            return Ok(shown(asked, no(UNAVAILABLE)));
        }
        let root = match self.workspace(&user.profile, false)?.0 {
            Access::Folder(root, _) => root,
            Access::Refused(why) => return Ok(shown(asked, no(why))),
        };
        let mut found = Vec::new();
        for category in CATEGORIES {
            let mut listed = match workspace::list(&root, &format!("artifacts/{category}")) {
                Ok(listed) => listed,
                Err(Wrong::Unsure) => return Err(Halt::HandOn),
                Err(_) => continue,
            };
            let Value::Array(entries) = listed["entries"].take() else {
                continue;
            };
            let is_one = |entry: &Value| {
                entry["kind"] == json!("file") && entry["path"].as_str().is_some_and(is_path)
            };
            let entries = entries.into_iter().filter(is_one);
            found.extend(entries.map(|entry| (category, entry)));
        }
        let paths = found.iter().filter_map(|(_, entry)| entry["path"].as_str());
        let paths: Vec<_> = paths.collect();
        let shares = self.artifacts.of_paths(&user.profile, &paths)?;
        let artifacts: Vec<_> = found
            .iter()
            .zip(&shares)
            .map(|((category, entry), share)| {
                Ok(json!({
                    "path": entry["path"],
                    "category": category,
                    "name": entry["name"],
                    "kind": self.kind(&root, &share.path)?,
                    "size": entry["size"],
                    "mtime": entry["mtime"],
                    "share": share.entry(),
                }))
            })
            .collect::<anyhow::Result<_>>()?;
        Ok(Said::json(StatusCode::OK, &json!({"artifacts": artifacts})))
    }

    /// One artifact, to show and to edit.
    pub(super) fn artifact(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let query = Query::read(&asked.call.query, MOST_FIELDS);
        let path = query.as_ref().and_then(|query| query.only("path"));
        let Some(path) = path.filter(|path| is_path(path)) else {
            return Ok(shown(asked, no((404, text("none")))));
        };
        if !self.has_workspaces()? {
            return Ok(shown(asked, no(UNAVAILABLE)));
        }
        let read = match self.read_file(asked, &user.profile, path, LARGEST)? {
            Ok(read) => read,
            Err(refused) => return Ok(shown(asked, refused)),
        };
        let shares = self.artifacts.of_paths(&user.profile, &[path]);
        let shares = shares.after_change()?; // what was read is counted
        let read = shares
            .first()
            .map(|share| self.with_share(read, share))
            .unwrap_or_default();
        Ok(Said::json(StatusCode::OK, &read.into()))
    }

    pub(super) fn create_artifact(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let field = |name| asked.words(name);
        let fields = (|| {
            let title = field("title").filter(|title| !strip(title).is_empty())?;
            let content = field("content")?;
            let category = field("category").filter(|one| CATEGORIES.contains(one))?;
            let kind = field("kind").filter(|kind| KINDS.contains(kind) && MADE.contains(kind))?;
            let language = match asked.body.get("language") {
                None => "",
                Some(language) => language.as_str()?,
            };
            let overwrite = asked.body.get("overwrite");
            if !overwrite.is_none_or(Value::is_boolean) {
                return None;
            }
            let extension = extension(kind, language)?;
            let path = format!("artifacts/{category}/{}.{extension}", slug(title.nfkd()));
            Some((title, path, content, overwrite.is_some_and(is_true)))
        })();
        let Some((title, path, content, overwrite)) = fields else {
            return Ok(shown(asked, bad("create")));
        };
        if !self.has_workspaces()? {
            return Ok(shown(asked, no(UNAVAILABLE)));
        }
        if let Err(refused) = contract(&asked.body, true) {
            return Ok(shown(asked, refused));
        }
        let done = self.change_files(
            asked,
            &user.profile,
            content.len(),
            &CREATING,
            None,
            |root| change::create(root, &path, content.as_bytes(), overwrite),
        )?;
        let done = match done {
            Ok(file) => {
                let share = self.artifacts.renew(&user.profile, &path, title);
                Ok(self.with_share(file, &share.after_change()?))
            }
            Err(refused) => Err(refused),
        };
        Ok(changed(asked, done))
    }

    /// The path of the artifact to change, or what is wrong with the request, by the name `none`.
    fn chosen<'a>(asked: &'a Asked<'_>, none: &str) -> Result<&'a str, Said> {
        let path = asked.words("path").ok_or_else(|| bad(none))?;
        if is_path(path) {
            Ok(path)
        } else {
            Err(bad("path"))
        }
    }

    /// Keeps an edited artifact. Nobody else sees it until it is shared again.
    pub(super) fn save_artifact(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let path = match Self::chosen(asked, "save") {
            Ok(path) => path,
            Err(refused) => return Ok(shown(asked, refused)),
        };
        let done = match self.save_text(asked, &user.profile, &SAVING_ARTIFACT, LARGEST)? {
            Ok(file) => {
                let private = Sharing {
                    mode: Mode::Private,
                    title: None,
                    list: None,
                    digest: "",
                };
                let share = self.artifacts.share(&user.profile, path, &private);
                Ok(self.with_share(file, &share.after_change()?))
            }
            Err(refused) => Err(refused),
        };
        Ok(changed(asked, done))
    }

    pub(super) fn delete_artifact(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let path = match Self::chosen(asked, "delete") {
            Ok(path) => path,
            Err(refused) => return Ok(shown(asked, refused)),
        };
        let done = self.delete_path(asked, &user.profile, Some(false))?;
        if done.is_ok() {
            self.artifacts.remove(&user.profile, path).after_change()?;
        }
        Ok(changed(asked, done))
    }

    /// Says who may see an artifact. They see the content it has now, and no other: a file that
    /// takes its place is nobody's to see until it is shared itself.
    pub(super) fn share_artifact(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let refuse = |refused| Ok(shown(asked, refused));
        let Ok(revision) = maybe(asked, "revision") else {
            return refuse(no(REVISION_MISSING));
        };
        let (Some(path), Some(mode), Ok(title)) = (
            asked.words("path"),
            asked.words("mode"),
            maybe(asked, "title"),
        ) else {
            return refuse(bad("share"));
        };
        let list = match asked.body.get("whitelist") {
            None | Some(Value::Null) => None,
            Some(Value::Array(entries)) => {
                let people = entries
                    .iter()
                    .map(|entry| person(&self.access.patterns, entry));
                match people.collect::<Result<Vec<_>, _>>() {
                    Ok(people) => Some(people),
                    Err(refused) => return refuse(refused),
                }
            }
            Some(_) => return refuse(bad("list")),
        };
        if !is_path(path) {
            return refuse(bad("path_shape"));
        }
        let mode = Mode::read(mode);
        let digest = if mode == Some(Mode::Private) {
            String::new()
        } else {
            match self.content(user, path, revision)? {
                Ok(content) => hex(&sha256(&content)),
                Err(refused) => return refuse(refused),
            }
        };
        let Some(mode) = mode else {
            return refuse(bad("mode"));
        };
        if list.as_ref().is_some_and(|list| list.len() > MOST_PEOPLE) {
            let words = text("many").replace("{most}", &MOST_PEOPLE.to_string());
            return refuse(no((400, &words)));
        }
        let sharing = Sharing {
            mode,
            title,
            list: list.as_deref(),
            digest: &digest,
        };
        let share = self.artifacts.share(&user.profile, path, &sharing)?;
        Ok(Said::json(StatusCode::OK, &json!({"share": share.entry()})))
    }

    /// The whole of an artifact that is still the `revision`, when that is given.
    fn content(
        &self,
        user: &Identity,
        path: &str,
        revision: Option<&str>,
    ) -> Result<Result<Vec<u8>, Said>, Halt> {
        if !self.has_workspaces()? {
            return Ok(Err(no(UNAVAILABLE)));
        }
        let root = match self.workspace(&user.profile, false)?.0 {
            Access::Folder(root, _) => root,
            Access::Refused(why) => return Ok(Err(no(why))),
        };
        Ok(match download::whole(&root, path, LARGEST, revision) {
            Ok(content) => Ok(content),
            Err(Wrong::Stale) => Err(no((409, text("changed")))),
            Err(_) => Err(no((404, text("gone")))),
        })
    }
}
