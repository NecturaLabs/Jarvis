//! The guides that Omarchy ships for coding agents, read as reference text.
//!
//! They lie in the system's own folder. Every folder on the way is opened without following a link, and
//! what is read must be the system's, with nobody else allowed to write to it. So no program of the user's
//! can put words into the prompt.

use std::path::PathBuf;

use jarvis_system::file::open_folder as open_whole;
use jarvis_tools_web::text::{inert_chars, is_space};
use rustix::{
    fd::OwnedFd,
    fs::{FileType, fstat},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use crate::{
    facts::{FACTS, say},
    front,
    market::digest,
    opened::{self, is_file, is_folder, is_only},
    parts::bounds,
    text::{cut_with_word, is_name, length, printable, start, strip},
};

/// One of Omarchy's guides: the name of its folder, what it says of itself, and its files.
#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Guide {
    pub name: String,
    pub description: String,
    #[serde(default)]
    files: Vec<String>,
}

impl Guide {
    /// What the prompt says of it: Jarvis's words for one that Jarvis knows, else its own first sentence
    /// that is no demand.
    pub fn summary(&self) -> String {
        if let Some(known) = FACTS.omarchy.summaries.get(&self.name) {
            return known.clone();
        }
        let demands = |sentence: &&str| !sentence.to_uppercase().starts_with("REQUIRED");
        let first = sentences(&self.description).into_iter().find(demands);
        first.map_or_else(
            || say("prompt", "omarchy_unknown", &[("name", &self.name)]),
            |first| cut_with_word(first.to_owned(), FACTS.limits.omarchy.summary),
        )
    }

    /// What it takes of the catalog with `files`: its line in the prompt and its files in the schema.
    fn size(&self, files: &[String]) -> usize {
        let files: usize = files.iter().map(|file| self.size_of(file)).sum();
        length(&self.name) + length(&self.summary()) + 6 + files
    }

    fn size_of(&self, file: &str) -> usize {
        length(&self.name) + length(file) + 4
    }
}

/// Splits after a `.`, `!` or `?` where the next word begins like a sentence.
fn sentences(text: &str) -> Vec<&str> {
    let mut sentences = Vec::new();
    let mut rest = text;
    let mut from = 0;
    while let Some(at) = rest[from..].find(['.', '!', '?']) {
        let end = from + at + 1;
        let next = rest[end..].trim_start_matches(is_space);
        let begins = |first: char| first.is_ascii_uppercase() || matches!(first, '"' | '\'' | '(');
        from = end;
        if next.len() < rest.len() - end && next.starts_with(begins) {
            sentences.push(&rest[..end]);
            rest = next;
            from = 0;
        }
    }
    sentences.push(rest);
    sentences
}

/// Where the guides lie, and whose they must be.
#[derive(Deserialize)]
pub struct Place {
    root: PathBuf,
    owner: u32,
}

impl Place {
    /// Where Omarchy installs them, as root.
    pub fn of_system() -> Self {
        Self {
            root: FACTS.omarchy.root.clone(),
            owner: 0,
        }
    }
}

/// The files of the guides in `place`, by guide.
pub fn files(place: &Place) -> Vec<(String, Vec<String>)> {
    let guides = installed(place).guides.into_iter();
    guides.map(|guide| (guide.name, guide.files)).collect()
}

/// The most parts a file can take when a result has `room`, whichever guide it is of.
pub fn most_parts(room: usize) -> usize {
    let limits = &FACTS.limits;
    let guides = FACTS.omarchy.notes.keys().map(String::as_str);
    let notes = guides.chain([""]).map(|guide| length(&note(guide, room)));
    let room = room.saturating_sub(limits.omarchy.headroom + notes.max().unwrap_or(0) + 1);
    let room = room.max(limits.part.least);
    limits.omarchy.bytes.div_ceil(room / 8) + 1
}

#[derive(Default, Serialize)]
pub struct Installed {
    pub(crate) guides: Vec<Guide>,
    /// What did not fit in the catalog: a guide, or one of its files.
    left_out: Vec<(String, Option<String>)>,
}

/// The guides in `place`, as many as the catalog holds.
pub fn installed(place: &Place) -> Installed {
    let Some(top) = open_top(place) else {
        return Installed::default();
    };
    let folders = opened::names_of(&top, FileType::Directory, is_name);
    let guides = folders
        .into_iter()
        .filter_map(|name| guide_in(&top, name, place.owner));
    fitted(guides.collect())
}

fn open_top(place: &Place) -> Option<OwnedFd> {
    owned_folder(open_whole(&place.root).ok()?, place.owner)
}

fn owned_folder(folder: OwnedFd, owner: u32) -> Option<OwnedFd> {
    let found = fstat(&folder).ok()?;
    (is_folder(&found) && is_only(owner, &found)).then_some(folder)
}

fn owned_file(folder: &OwnedFd, name: &str, owner: u32) -> Option<OwnedFd> {
    let file = opened::open_file(folder, name).ok()?;
    let found = fstat(&file).ok()?;
    (is_file(&found) && is_only(owner, &found)).then_some(file)
}

fn guide_in(top: &OwnedFd, name: String, owner: u32) -> Option<Guide> {
    let folder = owned_folder(opened::open_folder(top, &name).ok()?, owner)?;
    let first = &FACTS.omarchy.file;
    let mut files = opened::names_of(&folder, FileType::RegularFile, is_file_name);
    files.retain(|file| owned_file(&folder, file, owner).is_some());
    let at = files.iter().position(|file| file == first)?;
    let first = files.remove(at);
    let text = text_of(owned_file(&folder, &first, owner)?).ok()?;
    files.insert(0, first);
    let description = front::omarchy(&text, FACTS.limits.omarchy.description);
    (!description.is_empty()).then_some(Guide {
        name,
        description,
        files,
    })
}

/// `[A-Za-z0-9][A-Za-z0-9_-]{0,39}\.md`, whole.
fn is_file_name(name: &str) -> bool {
    name.strip_suffix(".md").is_some_and(|name| {
        name.len() <= 40
            && name.starts_with(|first: char| first.is_ascii_alphanumeric())
            && name
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
    })
}

/// The text of an open file. An error is the name of its words.
fn text_of(file: OwnedFd) -> Result<String, &'static str> {
    let read = opened::at_most(file, FACTS.limits.omarchy.bytes).map_err(|_| "missing")?;
    let read = read.ok_or("large")?;
    Ok(String::from_utf8_lossy(&read).into_owned())
}

/// Every guide's first file comes before any other file, so that more files never push a guide out.
fn fitted(all: Vec<Guide>) -> Installed {
    let mut room = FACTS.limits.omarchy.catalog;
    let mut fitted = Installed::default();
    let mut more = Vec::new();
    for mut guide in all {
        let others = guide.files.split_off(1);
        let size = guide.size(&guide.files);
        if size > room {
            fitted.left_out.push((guide.name, None));
            continue;
        }
        room -= size;
        fitted.guides.push(guide);
        more.push(others);
    }
    for (guide, others) in fitted.guides.iter_mut().zip(more) {
        for file in others {
            let size = guide.size_of(&file);
            if size > room {
                fitted.left_out.push((guide.name.clone(), Some(file)));
                continue;
            }
            room -= size;
            guide.files.push(file);
        }
    }
    fitted
}

/// Whether a guide fits a channel. A crash is looked into in a window, and an app is made in coding mode.
pub fn is_offered(name: &str, by_voice: bool, coding: bool) -> bool {
    let within = |names: &[String]| names.iter().any(|one| one == name);
    !(by_voice && within(&FACTS.omarchy.not_by_voice))
        && (coding || !within(&FACTS.omarchy.coding_only))
}

#[derive(Deserialize)]
pub struct Args {
    /// `guide/file`.
    file: String,
    #[serde(default = "one")]
    part: usize,
    /// Of the file, as an earlier part named it.
    version: Option<String>,
}

fn one() -> usize {
    1
}

#[derive(Deserialize)]
pub struct Setting {
    #[serde(flatten)]
    place: Place,
    /// The files that the model may name.
    listed: Vec<String>,
    /// The room of one result.
    room: usize,
}

/// Reads one part of one listed file, opened again the way it was listed.
pub fn read(args: &Args, setting: &Setting) -> Result<Value, String> {
    let because = |what| say("omarchy", what, &[("file", &args.file)]);
    let file = Some(&args.file).filter(|file| setting.listed.contains(file));
    let file = file.and_then(|file| file.split_once('/'));
    let file = file.filter(|(guide, file)| is_name(guide) && is_file_name(file));
    let (guide, file) = file.ok_or_else(|| because("missing"))?;
    let open = || {
        let folder = opened::open_folder(open_top(&setting.place)?, guide).ok()?;
        let folder = owned_folder(folder, setting.place.owner)?;
        owned_file(&folder, file, setting.place.owner)
    };
    let text = text_of(open().ok_or_else(|| because("missing"))?).map_err(because)?;
    let version = digest(&text, FACTS.limits.omarchy.version);
    if args.version.as_ref().is_some_and(|asked| *asked != version) {
        return Err(because("changed"));
    }
    let note = note(guide, setting.room);
    let text = part(&text, args, &version, setting.room, length(&note))?;
    Ok(json!({"text": text, "note": note, "origin": "os_skill"}))
}

/// Jarvis's word on a guide, given with each part of it.
fn note(guide: &str, room: usize) -> String {
    let facts = &FACTS.omarchy;
    if room < FACTS.limits.omarchy.short_below {
        return facts.short_note.clone();
    }
    let more = facts.notes.get(guide).map(String::as_str);
    format!("{}{}", facts.note, more.unwrap_or_default())
}

/// A part as the model reads it: a title, in the first one the headings, and the text.
fn part(
    text: &str,
    args: &Args,
    version: &str,
    room: usize,
    note: usize,
) -> Result<String, String> {
    let limits = &FACTS.limits.omarchy;
    let room = room.saturating_sub(limits.headroom + note + 1);
    let room = room.max(FACTS.limits.part.least);
    let mut parts = bounds(text, room, room);
    let mut listing = String::new();
    if parts.len() > 1 && room >= 2 * limits.index {
        parts = bounds(text, room, room - limits.index);
        if args.part == 1 {
            let ends: Vec<usize> = parts.iter().map(|part| part.end).collect();
            listing = index(text, &ends);
        }
    }
    let count = parts.len().to_string();
    let Some(within) = args.part.checked_sub(1).and_then(|at| parts.get(at)) else {
        let with = [("name", args.file.as_str()), ("count", &count)];
        return Err(say("read", "parts", &with));
    };
    let more = if args.part < parts.len() {
        let next = (args.part + 1).to_string();
        let with = [("next", next.as_str()), ("version", version)];
        format!("\n{}", say("omarchy", "more", &with))
    } else {
        String::new()
    };
    let with = [
        ("file", args.file.as_str()),
        ("part", &args.part.to_string()),
        ("count", &count),
    ];
    let title = say("omarchy", "title", &with);
    Ok(format!("{title}\n{listing}{}{more}", &text[within.clone()]))
}

/// A line that names the file's headings, each with the part it is in, as many as there is room for.
fn index(text: &str, ends: &[usize]) -> String {
    let lead = say("omarchy", "headings", &[]);
    let mut entries = Vec::new();
    let mut used = length(&lead);
    for (at, title) in headings(text) {
        let part = ends.iter().position(|end| at < *end);
        let part = part.map_or(ends.len(), |part| part + 1).to_string();
        let entry = say("omarchy", "heading", &[("title", &title), ("part", &part)]);
        let size = inert_chars(&entry) + 2;
        if size + used > FACTS.limits.omarchy.index - 1 {
            entries.push("…".to_owned());
            break;
        }
        used += size;
        entries.push(entry);
    }
    if entries.is_empty() {
        return String::new();
    }
    format!("{lead}{}\n", entries.join("; "))
}

/// The headings of the first three levels, each with where its line begins. A line of code is none.
fn headings(text: &str) -> Vec<(usize, String)> {
    let mut found = Vec::new();
    let mut in_code = false;
    let mut at = 0;
    for line in text.split('\n') {
        let first = strip(line);
        if first.starts_with("```") || first.starts_with("~~~") {
            in_code = !in_code;
        } else if let Some(title) = title(line).filter(|_| !in_code) {
            let title = printable(title);
            if !title.is_empty() {
                let limit = FACTS.limits.omarchy.heading;
                found.push((at, start(&title, limit).to_owned()));
            }
        }
        at += line.len() + 1;
    }
    found
}

/// `^#{1,3}[ \t]+(.+?)[ \t#]*$`.
fn title(line: &str) -> Option<&str> {
    let after = line.trim_start_matches('#');
    let is_heading = (1..=3).contains(&(line.len() - after.len()));
    let title = after.trim_start_matches([' ', '\t']);
    let first = title
        .chars()
        .next()
        .filter(|_| is_heading && title.len() < after.len())?;
    let kept = title.trim_end_matches([' ', '\t', '#']);
    // A title is never empty: of `# ##` it is the first `#`.
    Some(if kept.is_empty() {
        &title[..first.len_utf8()]
    } else {
        kept
    })
}
