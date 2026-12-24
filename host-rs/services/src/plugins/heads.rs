//! When the newest commit of each repository was first seen, and which ones the user accepted.
//!
//! The wait of a commit counts from when Jarvis saw it first, and never from the commit's own date,
//! which its author sets. One that cannot be read or
//! is of another form counts as empty, which only begins the waiting again.

use std::{collections::BTreeMap, ffi::OsStr, io, os::unix::ffi::OsStrExt as _, path::Path};

use jarvis_program::pyjson;
use jarvis_settings::address::LONGEST;
use jarvis_tools_guides::opened;
use rustix::fs::CWD;
use serde::{Deserialize, Serialize};
use serde_json::json;

use super::{KNOWS, git::is_commit};
use crate::files;

const FILE: &str = ".seen.json";
/// No later time than this is one: the end of the year 9998.
const LAST: f64 = 253_370_764_800.0;

/// A commit and a time in seconds.
type At = (String, f64);

/// What is known of one repository.
#[derive(Debug, Default, Deserialize, PartialEq, Serialize)]
struct Seen {
    /// In the order they were seen.
    seen: Vec<At>,
    accepted: Vec<String>,
    /// What was last said of one that is held: its newest commit, and until when.
    #[serde(
        default,
        deserialize_with = "some",
        skip_serializing_if = "Option::is_none"
    )]
    held: Option<At>,
}

impl Seen {
    /// Those that were seen after the commit that is used. A run that was killed before it could
    /// write down that it moved on leaves the others.
    fn newer(&self, installed: &str) -> impl Iterator<Item = &At> {
        let at = |commit: &str| self.seen.iter().find(|(known, _)| known == commit);
        let from = at(installed).map(|(_, at)| *at);
        let seen = self.seen.iter();
        seen.filter(move |(_, at)| from.is_none_or(|from| *at > from))
    }
}

/// A `null` is not what Jarvis writes for none.
fn some<'de, D: serde::Deserializer<'de>>(from: D) -> Result<Option<At>, D::Error> {
    At::deserialize(from).map(Some)
}

/// Whether a file with this name in the plugins' folder is a record that was not written to its end.
pub fn is_half(name: &OsStr) -> bool {
    let name = name.as_bytes();
    name.starts_with(b"..seen.json.") && name.ends_with(b".tmp")
}

#[derive(Debug, Default)]
pub struct Heads {
    of: BTreeMap<String, Seen>,
    changed: bool,
}

impl Heads {
    /// The record in the plugins' folder.
    pub fn load(root: &Path) -> Self {
        let read = || {
            let folder = opened::open_folder(CWD, root).ok()?;
            let limit = KNOWS.limits.record_bytes;
            Self::of(&opened::read(&folder, FILE, limit, "").ok()?)
        };
        read().unwrap_or_default()
    }

    fn of(text: &str) -> Option<Self> {
        #[derive(Deserialize)]
        struct Record {
            urls: BTreeMap<String, Seen>,
        }
        let limits = &KNOWS.limits;
        let mut of = serde_json::from_str::<Record>(text).ok()?.urls;
        let is_time = |at: f64| (0.0..LAST).contains(&at);
        let is_right = |(address, about): (&String, &Seen)| {
            let mut seen = about.seen.iter().chain(&about.held);
            fits(address)
                && seen.all(|(commit, at)| is_commit(commit) && is_time(*at))
                && about.accepted.iter().all(|commit| is_commit(commit))
        };
        if of.len() > limits.repositories || !of.iter().all(is_right) {
            return None;
        }
        for about in of.values_mut() {
            newest(&mut about.seen);
            newest(&mut about.accepted);
        }
        Some(Self { of, changed: false })
    }

    /// Writes the record whole or not at all.
    pub fn save(&mut self, root: &Path) -> io::Result<()> {
        if !self.changed {
            return Ok(());
        }
        opened::open_folder(CWD, root)?; // a link is not written through
        let path = root.join(FILE);
        let path = path.to_str().ok_or(io::ErrorKind::InvalidFilename)?;
        let text = pyjson::indented(&json!({"urls": self.of})) + "\n";
        files::write(path, text.as_bytes(), files::PRIVATE)?;
        self.changed = false;
        Ok(())
    }

    /// Notes that `commit` is the newest at this time. One that was seen before keeps its time.
    ///
    /// An address that is too long is not noted, or the whole record could not be read any more. Its
    /// repository then never moves on.
    pub fn see(&mut self, address: &str, commit: &str, now: f64) {
        if !fits(address) {
            return;
        }
        let about = self.of.entry(address.to_owned()).or_default();
        if about.seen.iter().all(|(known, _)| known != commit) {
            about.seen.push((commit.to_owned(), now));
            newest(&mut about.seen);
            self.changed = true;
        }
    }

    pub fn first_seen(&self, address: &str, commit: &str) -> Option<f64> {
        let mut seen = self.of.get(address)?.seen.iter();
        seen.find(|(known, _)| known == commit).map(|(_, at)| *at)
    }

    /// Notes that the user accepted a commit: the next update takes it at once.
    pub fn accept(&mut self, address: &str, commit: &str, now: f64) {
        self.see(address, commit, now);
        let Some(about) = self.of.get_mut(address) else {
            return;
        };
        if !about.accepted.iter().any(|known| known == commit) {
            about.accepted.push(commit.to_owned());
            newest(&mut about.accepted);
            self.changed = true;
        }
    }

    /// The commits that may be used, the newest first: those that waited or were accepted. A newer
    /// one does not hold up an older one.
    pub fn ready(&self, address: &str, installed: &str, now: f64, wait: f64) -> Vec<String> {
        let Some(about) = self.of.get(address) else {
            return Vec::new();
        };
        let is_ready = |(commit, at): &&At| about.accepted.contains(commit) || now - at >= wait;
        let mut ready: Vec<&At> = about.newer(installed).filter(is_ready).collect();
        ready.sort_by(|one, other| (other.1.total_cmp(&one.1)).then_with(|| other.0.cmp(&one.0)));
        ready
            .into_iter()
            .map(|(commit, _)| commit.clone())
            .collect()
    }

    /// When the first of those that wait has waited long enough.
    pub fn next(&self, address: &str, installed: &str, now: f64, wait: f64) -> f64 {
        let about = self.of.get(address).into_iter();
        let waiting = about.flat_map(|about| about.newer(installed));
        let first = waiting.map(|(_, at)| *at).reduce(f64::min);
        first.unwrap_or(now) + wait
    }

    /// Notes that a commit is held. Returns whether that is new.
    pub fn announce(&mut self, address: &str, commit: &str, until: f64) -> bool {
        let said = Some((commit.to_owned(), until));
        // One whose address is too long is told of each time.
        let Some(about) = self.of.get_mut(address).filter(|about| about.held != said) else {
            return !self.of.contains_key(address);
        };
        about.held = said;
        self.changed = true;
        true
    }

    /// Forgets a commit that is used now, and every one seen before it.
    pub fn moved(&mut self, address: &str, commit: &str) {
        let at = self.first_seen(address, commit);
        if let Some(about) = self.of.get_mut(address) {
            about
                .seen
                .retain(|(_, seen)| at.is_none_or(|at| *seen > at));
            about.accepted.retain(|known| known != commit);
            about.held = None;
            self.changed = true;
        }
    }

    /// Forgets a commit alone: it is no longer on the branch.
    pub fn forget(&mut self, address: &str, commit: &str) {
        if let Some(about) = self.of.get_mut(address) {
            about.seen.retain(|(known, _)| known != commit);
            about.accepted.retain(|known| known != commit);
            about.held = None;
            self.changed = true;
        }
    }

    /// Forgets a repository, of which nothing waits.
    pub fn clear(&mut self, address: &str) {
        self.changed |= self.of.remove(address).is_some();
    }

    pub fn keep_only(&mut self, addresses: &[&str]) {
        let before = self.of.len();
        self.of.retain(|address, _| addresses.contains(&&**address));
        self.changed |= self.of.len() != before;
    }
}

/// Whether an address is short enough to be kept, as the settings take it.
fn fits(address: &str) -> bool {
    address.chars().count() <= LONGEST
}

/// Leaves the newest of what is kept in order.
fn newest<T>(all: &mut Vec<T>) {
    let more = all.len().saturating_sub(KNOWS.limits.heads);
    all.drain(..more);
}

#[cfg(test)]
mod tests {
    use super::*;

    const COMMIT: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

    /// A record of one repository.
    fn record(seen: &str, more: &str) -> Option<Heads> {
        Heads::of(&format!(
            r#"{{"urls": {{"https://a.example/b": {{"seen": {seen}{more}}}}}}}"#
        ))
    }

    #[test]
    fn a_record_that_names_no_commits_is_none() {
        let seen = format!(r#"[["{COMMIT}", 5.5]]"#);
        let held = format!(r#", "accepted": ["{COMMIT}"], "held": ["{COMMIT}", 6]"#);
        let heads = record(&seen, &held).unwrap();
        assert_eq!(heads.first_seen("https://a.example/b", COMMIT), Some(5.5));
        // What is taken for a commit is an argument of Git.
        for wrong in [
            "--upload-pack=x",
            "HEAD",
            "",
            &COMMIT[1..],
            &COMMIT.to_uppercase(),
        ] {
            let one = format!(r#"[["{wrong}", 5]]"#);
            assert!(record(&one, r#", "accepted": []"#).is_none(), "{wrong}");
            let accepted = format!(r#", "accepted": ["{wrong}"]"#);
            assert!(record(&seen, &accepted).is_none(), "{wrong}");
            let held = format!(r#", "accepted": [], "held": ["{wrong}", 5]"#);
            assert!(record(&seen, &held).is_none(), "{wrong}");
        }
        for time in ["-1", "1e300", "true", "\"5\""] {
            let one = format!(r#"[["{COMMIT}", {time}]]"#);
            assert!(record(&one, r#", "accepted": []"#).is_none(), "{time}");
        }
    }

    #[test]
    fn the_newest_of_a_repository_are_kept_and_an_address_without_end_is_not() {
        const URL: &str = "https://a.example/b";
        let most = KNOWS.limits.heads;
        let mut heads = Heads::default();
        for number in 0..most + 5 {
            heads.see(URL, &format!("{number:040x}"), number as f64);
        }
        heads.see(&format!("{URL}{}", "x".repeat(LONGEST)), COMMIT, 1.0);
        let home = tempfile::tempdir().unwrap();
        heads.save(home.path()).unwrap();
        let read = Heads::load(home.path());
        assert_eq!(read.of.len(), 1);
        let seen: Vec<f64> = read.of[URL].seen.iter().map(|(_, at)| *at).collect();
        let newest: Vec<f64> = (5..most + 5).map(|number| number as f64).collect();
        assert_eq!(seen, newest);
    }
}
