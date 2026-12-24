//! How the tools beside the engine change files of the user's folder.
//!
//! A file is changed only when the model has read all of it, and only while it is still that. One
//! instance is for one request: nothing it knows of a file outlives it.

use std::{
    collections::{BTreeMap, BTreeSet, HashMap},
    fs::File,
    io::Read as _,
    path::{Path, PathBuf},
    sync::LazyLock,
};

use jarvis_contracts::{Json, LIMITS, TEXTS, artifacts::is_path};
use jarvis_gate::{Args, Request, is_from_outside, names_a_file};
use jarvis_system::inside::Inside;
use jarvis_tools_pc::{boundary::Boundary, plaintext::Encoding};
use regex_lite::Regex;
use rustix::fs::{FileType, OFlags, Stat, fstat};
use serde_json::Value;
use unicode_normalization::is_nfc;

use super::refused::{No, Why};
use crate::{
    store::{hex, sha256},
    workspace::{Wrong, change, open, parts, revision},
};

const SAID: Json = TEXTS.at("file_change");
const FILES: Json = Json::new(include_str!("../../../../contracts/files.json"));
/// The most that is read of a file to change it.
const LARGEST_READ: u64 = FILES.at("limits").at("read_bytes").whole() as u64;
const LARGEST_ARTIFACT: usize = LIMITS.at("artifact").at("bytes").whole();
/// How many replacements may wait for their review.
const MOST_REVIEWS: usize = 256;
const STALE: &str = "stale_revision: the file changed. Read it again before editing.";
const PARTIAL: &str = "incomplete_read: read all parts of the current file first.";
const UNSHOWN: &str =
    "incomplete_read: read all parts of it first (artifact_list with its path, or read_file).";
const UTF_8_MARK: &[u8] = &[0xef, 0xbb, 0xbf];

/// What a replacement may lose without anybody meaning it, and how a line shows it.
static REMOVALS: LazyLock<[(&str, Regex); 5]> = LazyLock::new(|| {
    [
        ("controls", r"<(?:button|input|select|textarea|a)\b"),
        ("handlers", r"\bon[A-Z]\w*|addEventListener"),
        ("assets", r"\b(?:src|href|url|import)\b"),
        ("fields", r#"(?:name=|[\w"']+:)"#),
        ("tests", r"\b(?:test\w*|assert|expect|it)\b"),
    ]
    .map(|(name, looks)| (name, Regex::new(looks).expect("a pattern of this file")))
});

fn no(name: &str, category: &'static str) -> No {
    No::refused(SAID.at(name).words(), category)
}

fn stale() -> No {
    No::refused(STALE, "stale")
}

/// Why a change was not made, in words for the model.
fn wrong(wrong: Wrong) -> No {
    match wrong {
        Wrong::Stale => stale(),
        Wrong::Value | Wrong::TooLarge => no("refused", ""),
        Wrong::Busy => no("busy", ""),
        // It may have been written.
        Wrong::Io | Wrong::Exists => No::new(Why::Uncertain, SAID.at("unconfirmed").words(), ""),
    }
}

/// Opens the one file at `path` and never what a link leads to.
fn opened(root: &Path, path: &str) -> Result<(File, Stat), Wrong> {
    let root = Inside::root(root)?;
    let parts = parts(path)?;
    let (name, above) = parts.split_last().ok_or(Wrong::Value)?;
    let file = open(&root, above)?.file(name, OFlags::RDONLY | OFlags::NONBLOCK)?;
    let info = fstat(&file)?;
    let is_file = FileType::from_raw_mode(info.st_mode) == FileType::RegularFile;
    if !is_file || info.st_nlink != 1 {
        return Err(Wrong::Io);
    }
    Ok((file, info))
}

/// Names one state of a file as the engine does (`storage::info` in `cli-rs/local`).
pub fn revision_of_engine(info: &Stat) -> String {
    let nanos = |seconds, part| i128::from(seconds) * 1_000_000_000 + i128::from(part);
    let changed = nanos(info.st_mtime, info.st_mtime_nsec);
    let touched = nanos(info.st_ctime, info.st_ctime_nsec);
    let (device, inode, mode, size) = (info.st_dev, info.st_ino, info.st_mode, info.st_size);
    let state = format!("({device}, {inode}, {mode}, {size}, {changed}, {touched})");
    hex(&sha256(state.as_bytes()))
}

/// What the model knows of the files that a request changes.
pub struct Edits {
    pub root: PathBuf,
    boundary: Boundary,
    /// The revision of each file that the model has read whole.
    reads: HashMap<String, String>,
    /// The replacements that wait for their review, by a digest of the file's path.
    pub reviews: BTreeMap<String, String>,
}

impl Edits {
    pub fn new(root: PathBuf, boundary: Boundary) -> Self {
        Self {
            root,
            boundary,
            reads: HashMap::new(),
            reviews: BTreeMap::new(),
        }
    }

    /// Takes a path to write to as it is, or says that it is another spelling of one.
    pub fn writable(&self, path: &str) -> Result<(), No> {
        let judged = self.boundary.writable(path);
        let judged = judged.map_err(|failed| No::refused(failed.text, ""))?;
        let is_exact = judged == self.root.join(path)
            && is_nfc(path)
            && !path.split('/').any(|part| part == "..");
        if is_exact {
            Ok(())
        } else {
            Err(no("not_exact", "target"))
        }
    }

    /// Refuses a target that only outside text has named.
    pub fn check_name(&self, path: &str, request: &Request) -> Result<(), No> {
        let root = self.root.to_string_lossy();
        let target = self.root.join(path);
        let named = names_a_file(&target.to_string_lossy(), &root, request);
        named.map_or(Ok(()), |_| Err(no("named_outside", "target")))
    }

    /// Holds a document to the same rules: where it is made, that its source is the file it names, and
    /// that nothing goes into it which only outside text gave.
    pub fn check_document(&self, args: &Args, request: &Request) -> Result<(), No> {
        let word = |name: &str| args.get(name).and_then(Value::as_str);
        let output = word("output").unwrap_or_default();
        self.writable(output)?;
        self.check_name(output, request)?;
        let lists = ["changes", "fields"].into_iter();
        let mut items = lists
            .filter_map(|name| args.get(name)?.as_array())
            .flatten();
        let is_theirs = |item: &Value| {
            let mut values = ["name", "target", "value"].into_iter();
            values.any(|key| {
                item[key]
                    .as_str()
                    .is_some_and(|it| is_from_outside(it, request))
            })
        };
        if items.any(is_theirs) {
            let text = TEXTS.at("document").at("unverified").words();
            return Err(No::refused(text, "target"));
        }
        let Some(source) = word("path") else {
            return Ok(());
        };
        let judged = self.boundary.readable(source, false);
        let judged = judged.map_err(|failed| No::refused(failed.text, ""))?;
        if judged == self.root.join(source) {
            Ok(())
        } else {
            Err(No::refused("Use the exact workspace file.", ""))
        }
    }

    /// Takes the engine's word that it read all of a file, if the file is still the same. Of one that
    /// changed since, only that is kept: it must be read again.
    pub fn read_by_engine(&mut self, path: &str, read: &str) {
        if self.writable(path).is_err() {
            return; // the call itself says what is wrong with it
        }
        let Ok((_, info)) = opened(&self.root, path) else {
            return;
        };
        if revision_of_engine(&info) == read {
            self.reads.insert(path.into(), revision(&info));
        } else {
            self.reads.entry(path.into()).or_insert_with(|| read.into());
        }
    }

    /// The state of a file before it is shown, for [`Self::was_shown`].
    pub fn revision(&self, path: &str) -> Result<String, No> {
        self.writable(path)?;
        let (_, info) = opened(&self.root, path).map_err(wrong_to_read)?;
        Ok(revision(&info))
    }

    /// The model has all of the file as it was at `revision`.
    pub fn was_shown(&mut self, path: &str, revision: String) {
        self.reads.insert(path.into(), revision);
    }

    /// The revision of a file that the model has read and nobody changed since.
    fn current(&self, path: &str) -> Result<String, No> {
        let Some(read) = self.reads.get(path) else {
            return Err(No::refused(UNSHOWN, "incomplete"));
        };
        if *read == self.revision(path)? {
            Ok(read.clone())
        } else {
            Err(stale())
        }
    }

    fn content(&self, path: &str, expected: &str) -> Result<Vec<u8>, No> {
        let (mut file, info) = opened(&self.root, path).map_err(wrong_to_read)?;
        let size = u64::try_from(info.st_size).unwrap_or(u64::MAX);
        if size > LARGEST_READ {
            return Err(No::refused(PARTIAL, "incomplete"));
        }
        let mut data = Vec::new();
        let read = file.by_ref().take(LARGEST_READ + 1).read_to_end(&mut data);
        let now = fstat(&file);
        let is_same = now.is_ok_and(|now| revision(&now) == expected);
        if read.is_err() || data.len() as u64 != size || !is_same {
            return Err(stale());
        }
        Ok(data)
    }

    /// Has the model look at what a replacement takes away, once for each text.
    fn review(&mut self, path: &str, old: &str, new: &Replacement<'_>) -> Result<(), No> {
        let words = format!("{path}\0{}\0{}", new.revision, new.content);
        let stamp = hex(&sha256(words.as_bytes()))[..16].to_owned();
        let name = hex(&sha256(path.as_bytes()));
        if new.review == Some(&stamp) && self.reviews.get(&name) == Some(&stamp) {
            return Ok(());
        }
        if !self.reviews.contains_key(&name) && self.reviews.len() >= MOST_REVIEWS {
            let text =
                "The replacement review limit was reached. Finish the pending reviews first.";
            return Err(No::refused(text, ""));
        }
        let kept: BTreeSet<_> = new.content.lines().collect();
        let removed: BTreeSet<_> = old.lines().filter(|line| !kept.contains(line)).collect();
        let is_lost = |looks: &Regex| removed.iter().any(|line| looks.is_match(line));
        let lost = REMOVALS.iter().filter(|(_, looks)| is_lost(looks));
        let mut lost = lost.map(|(name, _)| *name).collect::<Vec<_>>().join(", ");
        if lost.is_empty() {
            lost = "existing behavior".into();
        }
        let text = format!(
            "Review {} removed or changed lines. Check {lost}. Prefer an exact edit. To apply the \
             reviewed replacement, use review={stamp}.",
            removed.len()
        );
        self.reviews.insert(name, stamp);
        Err(No::new(Why::Review, text, "review"))
    }

    /// Makes, changes or deletes an artifact. `prepare` has bound the page of a report to `args`. Gives
    /// what the model reads.
    pub fn write(&mut self, tool: &str, args: &Args, request: &Request) -> Result<String, No> {
        let word = |name: &str| args.get(name).and_then(Value::as_str);
        let is_new = tool == "artifact_create";
        let path = if is_new {
            if args.get("overwrite") == Some(&Value::Bool(true)) {
                return Err(No::refused(EXISTS, ""));
            }
            jarvis_tools_artifacts::new_path(args)
        } else {
            word("path").unwrap_or_default().to_owned()
        };
        if !is_new && !is_path(&path) {
            return Err(no("refused", ""));
        }
        self.writable(&path)?;
        self.check_name(&path, request)?;
        let content = word("content").unwrap_or_default();
        if content.contains('\0') || content.len() > LARGEST_ARTIFACT {
            return Err(No::refused("Use text within the file size limit.", ""));
        }
        let root = Inside::root(&self.root).map_err(|error| wrong(error.into()))?;
        if is_new {
            let made = change::create(&root, &path, content.as_bytes(), false);
            let made = made.map_err(|error| match error {
                Wrong::Exists => No::refused(EXISTS, ""), // nothing was written over it
                error => wrong(error),
            })?;
            self.reads.insert(path.clone(), of(&made));
            return Ok(format!("Created {path}."));
        }
        // A report's page was made from the one that is there, and the model has seen of that what it
        // changes. What a change does not name stays as it was.
        let built = word("built");
        let revision = match built {
            Some(_) => self.revision(&path)?,
            None => self.current(&path)?,
        };
        if tool == "artifact_delete" {
            change::delete(&root, &path, false, Some(&revision)).map_err(wrong)?;
            self.reads.remove(&path);
            return Ok(format!("Deleted {path}."));
        }
        let old = self.content(&path, &revision)?;
        if let Some(built) = built {
            if jarvis_tools_artifacts::stamp(&String::from_utf8_lossy(&old)) != built {
                let changed = TEXTS.at("artifact_tools").at("changed").words();
                return Err(No::refused(changed, "stale"));
            }
            let data = content.as_bytes();
            change::update(&root, &path, data, Some(&revision)).map_err(wrong)?;
            self.reads.remove(&path); // what was read is no longer there
            return Ok(format!("Changed {path}."));
        }
        let (text, data) = encoded(&old, content)?;
        let new = Replacement {
            revision: &revision,
            content,
            review: word("review"),
        };
        self.review(&path, &text, &new)?;
        if data.len() as u64 > LARGEST_READ {
            return Err(No::refused(PARTIAL, "incomplete"));
        }
        let changed = change::update(&root, &path, &data, Some(&revision)).map_err(wrong)?;
        self.reviews.remove(&hex(&sha256(path.as_bytes())));
        self.reads.insert(path.clone(), of(&changed));
        Ok(format!("Changed {path}."))
    }
}

const EXISTS: &str = "Read the existing artifact and use artifact_update.";

/// A new text for a file at `revision`, and the code of its review if the model sent one.
struct Replacement<'a> {
    revision: &'a str,
    content: &'a str,
    review: Option<&'a str>,
}

/// Why a file that nothing was written to cannot be read.
fn wrong_to_read(_: Wrong) -> No {
    no("refused", "")
}

/// The revision of a file that was just written.
fn of(written: &serde_json::Map<String, Value>) -> String {
    written["revision"].as_str().unwrap_or_default().into()
}

/// The text of a file, and the bytes of another one in the same encoding with the same mark.
fn encoded(old: &[u8], content: &str) -> Result<(String, Vec<u8>), No> {
    let bad = || No::refused("Use a valid text file.", "");
    let encoding = Encoding::of(old).ok_or_else(bad)?;
    let mark = match encoding {
        Encoding::Utf8 if old.starts_with(UTF_8_MARK) => 3,
        Encoding::Utf8 => 0,
        Encoding::Utf16Little | Encoding::Utf16Big => 2,
    };
    let (mark, text) = old.split_at(mark);
    let text = encoding.read(text).ok_or_else(|| no("refused", ""))?;
    Ok((text, [mark, &encoding.written(content)].concat()))
}

#[cfg(test)]
mod tests;
