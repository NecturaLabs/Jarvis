//! Marketplaces of plugins in the Claude Code format: which plugins one lists, and where each lies.

use std::path::Path;

use jarvis_settings::address::{is_github_repository, repository};
use rustix::fd::OwnedFd;
use sha2::{Digest as _, Sha256};

use crate::{
    facts::{FACTS, say},
    json::{self, Json},
    opened::{self, Unread, descend, open_root},
    text::is_name,
};

const MARKETPLACES: &str = "marketplaces";
const SOURCES: &str = "sources";

/// Where a plugin lies.
#[derive(Clone, Debug)]
pub enum Source {
    /// In a repository of its own, by the name of its folder.
    Repository(String),
    /// In a folder of its marketplace.
    Folder(Vec<String>),
}

pub struct Entry {
    pub name: String,
    pub source: Source,
}

/// A marketplace that was read, with its folder held open: its plugins are read from the very copy
/// that lists them, even when an update puts another in its place meanwhile.
pub struct Market {
    pub name: String,
    pub entries: Vec<Entry>,
    /// Why entries were left out.
    pub refused: Vec<String>,
    folder: OwnedFd,
}

impl Market {
    /// Opens the folder of one of its plugins.
    pub fn open(&self, root: &Path, source: &Source) -> Result<OwnedFd, Unread> {
        match source {
            Source::Repository(folder) => descend(&open_root(root)?, &[SOURCES, folder]),
            Source::Folder(parts) => descend(&self.folder, parts),
        }
    }
}

/// Reads the marketplace that was downloaded for `spec` below `root`.
pub fn read(root: &Path, spec: &str) -> Result<Market, Unread> {
    let folder = folder_of(spec).map_err(Unread::Because)?;
    let folder = descend(&open_root(root)?, &[MARKETPLACES, &folder])?;
    let within = descend(&folder, &[".claude-plugin"])?;
    let limit = FACTS.limits.plugins.marketplace_bytes;
    let shared = say("plugins", "shared", &[]);
    let text = opened::read(&within, "marketplace.json", limit, &shared)?;
    let (name, entries, refused) =
        parse(&text).map_err(|what| Unread::Because(say("plugins", what, &[])))?;
    Ok(Market {
        name,
        entries,
        refused,
        folder,
    })
}

type Parsed = (String, Vec<Entry>, Vec<String>);

/// The name, the plugins and why others were left out. An error is the name of its words.
fn parse(text: &str) -> Result<Parsed, &'static str> {
    let Json::Object(top) = json::read(text).ok_or("json")? else {
        return Err("object");
    };
    let name = match top.get("name") {
        Some(Json::Text(name)) if is_name(name) => name.clone(),
        _ => return Err("name"),
    };
    let Some(Json::List(listed)) = top.get("plugins") else {
        return Err("list");
    };
    let limit = FACTS.limits.plugins.entries;
    let mut entries: Vec<Entry> = Vec::new();
    let mut refused = Vec::new();
    for one in listed.iter().take(limit) {
        let named = match one {
            Json::Object(one) => one.get("name").map(|name| (name, one.get("source"))),
            _ => None,
        };
        let (name, source) = match named {
            Some((Json::Text(name), source)) if is_name(name) => (name, source),
            _ => {
                refused.push(say("plugins", "entry_name", &[]));
                continue;
            }
        };
        let source = if entries.iter().any(|entry| entry.name == *name) {
            Err(say("plugins", "entry_twice", &[]))
        } else {
            source_of(source)
        };
        match source {
            Err(why) => refused.push(format!("{name}: {why}")),
            Ok(source) => entries.push(Entry {
                name: name.clone(),
                source,
            }),
        }
    }
    if listed.len() > limit {
        refused.push(say("plugins", "entries", &[("limit", &limit.to_string())]));
    }
    Ok((name, entries, refused))
}

fn source_of(source: Option<&Json>) -> Result<Source, String> {
    let because = |what| Err(say("plugins", what, &[]));
    let fields = match source {
        Some(Json::Text(folder)) => {
            if folder != "." && !folder.starts_with("./") {
                return because("source_folder");
            }
            let parts = folder.split('/').skip(1).filter(|part| !part.is_empty());
            let parts: Vec<String> = parts.map(str::to_owned).collect();
            return if parts.iter().all(|part| is_plain(part)) {
                Ok(Source::Folder(parts))
            } else {
                because("source_plain")
            };
        }
        Some(Json::Object(fields)) => fields,
        _ => return because("source_kind"),
    };
    if fields.contains_key("ref") || fields.contains_key("sha") {
        return because("source_pinned");
    }
    let text = |key| match fields.get(key) {
        Some(Json::Text(text)) => Some(text.as_str()),
        _ => None,
    };
    let address = match (text("source"), text("repo"), text("url")) {
        (Some("github"), Some(repo), _) if !is_github_repository(repo) => {
            return because("source_github");
        }
        (Some("github"), Some(repo), _) => repo,
        (Some("url"), _, Some(url)) => url,
        _ => return because("source_other"),
    };
    folder_of(address).map(Source::Repository)
}

/// A plain name of a folder: no way up, and nothing hidden.
fn is_plain(part: &str) -> bool {
    !part.starts_with('.')
        && part
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b'-'))
}

/// What the folder of a repository is called: its address as one name, then a digest of it, so that no
/// two addresses share one.
fn folder_of(source: &str) -> Result<String, String> {
    let limits = &FACTS.limits.plugins;
    let (host, path) = repository(source)?;
    let whole = host + &path;
    let mut flat = String::new();
    for letter in whole.trim_matches('/').chars() {
        if letter.is_ascii_alphanumeric() || matches!(letter, '.' | '_') {
            flat.push(letter);
        } else if letter == '-' || !flat.ends_with(CUT) {
            flat.push(if letter == '-' { '-' } else { CUT });
        }
    }
    let flat = flat.replace(CUT, "-");
    let flat = Some(flat.trim_matches(['.', '-'])).filter(|flat| !flat.is_empty());
    let flat: String = flat
        .unwrap_or("source")
        .chars()
        .take(limits.folder_name - limits.digest - 1)
        .collect();
    let digest = digest(&whole, limits.digest);
    Ok(format!("{flat}-{digest}"))
}

/// Stands for letters that a folder's name does not have, until the name is whole: a run of them is one
/// hyphen, and the address's own hyphens all stay.
const CUT: char = '\0';

/// The first `characters` of a text's SHA-256, in hexadecimal.
pub fn digest(text: &str, characters: usize) -> String {
    let digest = Sha256::digest(text.as_bytes());
    let digest: String = digest.iter().map(|byte| format!("{byte:02x}")).collect();
    digest[..characters].to_owned()
}
