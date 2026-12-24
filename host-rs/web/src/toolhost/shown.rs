//! The pictures that a request shows the user, handed to the server.

use std::{
    collections::HashSet,
    io::Read as _,
    path::{Path, PathBuf},
};

use base64::prelude::{BASE64_STANDARD, Engine as _};
use jarvis_contracts::LIMITS;
use jarvis_outgoing::text::is_printable;
use jarvis_pictures::{PC_PIXELS, prepare_within};
use jarvis_system::inside::Inside;
use rustix::fs::OFlags;
use serde_json::{Value, json};

const SHOWS: [&str; 2] = ["show_image", "browser_screenshot"];
/// For one reply.
const MOST: usize = 4;
const LARGEST: usize = LIMITS.at("reply_picture").at("bytes").whole();
const LARGEST_KEPT: u64 = 5 * 1024 * 1024;
const LONGEST_CAPTION: usize = 300;
const NO_CAPTION: &str = "Image from the web";

pub struct Shown {
    /// Where the tools keep what they show.
    folder: PathBuf,
    seen: HashSet<String>,
}

/// Whether it is the name of a picture that the tools kept.
fn is_kept(name: &str) -> bool {
    let name = name
        .strip_suffix(".png")
        .or_else(|| name.strip_suffix(".jpg"));
    name.is_some_and(|name| {
        name.len() == 24 && name.bytes().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f'))
    })
}

impl Shown {
    pub fn new(folder: PathBuf) -> Self {
        Self {
            folder,
            seen: HashSet::new(),
        }
    }

    /// The line for the picture that a call showed, once for each.
    pub fn line(&mut self, tool: &str, path: &str, caption: &str) -> Option<Value> {
        if !SHOWS.contains(&tool) || self.seen.len() >= MOST || self.seen.contains(path) {
            return None;
        }
        let at = Path::new(path);
        let name = at.file_name()?.to_str().filter(|name| is_kept(name))?;
        if at.parent() != Some(&*self.folder) {
            return None;
        }
        let file = Inside::root(&self.folder).ok()?;
        let file = file.file(name, OFlags::RDONLY | OFlags::NONBLOCK).ok()?;
        if !file.metadata().ok()?.is_file() {
            return None;
        }
        let mut data = Vec::new();
        file.take(LARGEST_KEPT + 1).read_to_end(&mut data).ok()?;
        if data.len() as u64 > LARGEST_KEPT {
            return None;
        }
        let made = [1024, 640, 320].into_iter().find_map(|side| {
            let picture = prepare_within(&data, PC_PIXELS, side).ok()?;
            (picture.bytes.len() <= LARGEST).then_some(picture)
        })?;
        self.seen.insert(path.into());
        let caption = caption.chars().take(LONGEST_CAPTION);
        let caption: String = caption.filter(|c| is_printable(*c)).collect();
        let caption = if caption.is_empty() {
            NO_CAPTION
        } else {
            &caption
        };
        Some(json!({"shown_image": BASE64_STANDARD.encode(&made.bytes), "caption": caption}))
    }
}
