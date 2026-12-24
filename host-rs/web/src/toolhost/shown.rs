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

#[cfg(test)]
mod tests {
    use std::fs;

    use super::*;

    const DOT: &[u8] = include_bytes!("../../../agent/tests/dot.png");

    /// The folder of the pictures, one kept under each letter, and where they are.
    fn kept(letters: &str) -> (tempfile::TempDir, Vec<String>) {
        let folder = tempfile::tempdir().unwrap();
        let at = |letter: char| folder.path().join(letter.to_string().repeat(24) + ".png");
        let files = letters.chars().map(|letter| {
            fs::write(at(letter), DOT).unwrap();
            at(letter).to_str().unwrap().to_owned()
        });
        let files = files.collect();
        (folder, files)
    }

    #[test]
    fn a_picture_of_a_tool_that_shows_is_handed_over_once() {
        let (folder, files) = kept("abc");
        let mut shown = Shown::new(folder.path().into());
        let line = shown.line("show_image", &files[0], "Good").unwrap();
        assert_eq!(line["caption"], "Good");
        let sent = BASE64_STANDARD.decode(line["shown_image"].as_str().unwrap());
        assert!(sent.unwrap().starts_with(b"\x89PNG"));
        assert_eq!(shown.line("show_image", &files[0], "Good"), None);
        assert!(shown.line("browser_screenshot", &files[1], "").is_some());
        assert_eq!(shown.line("pc_screenshot", &files[2], ""), None);
    }

    #[test]
    fn only_what_the_tools_kept_is_read() {
        let (folder, files) = kept("a");
        let (_other, elsewhere) = kept("b");
        let at = |name: &str| folder.path().join(name);
        fs::write(at("bad.png"), DOT).unwrap();
        fs::write(at(&("c".repeat(24) + ".png")), "").unwrap();
        fs::write(at(&("c".repeat(24) + ".jpg")), "no picture").unwrap();
        fs::create_dir(at(&("d".repeat(24) + ".png"))).unwrap();
        std::os::unix::fs::symlink(&elsewhere[0], at(&("e".repeat(24) + ".png"))).unwrap();
        let huge = fs::File::create(at(&("f".repeat(24) + ".png"))).unwrap();
        huge.set_len(LARGEST_KEPT + 1).unwrap();
        let mut shown = Shown::new(folder.path().into());
        for name in ["bad.png".to_owned(), "0".repeat(24) + ".png"]
            .into_iter()
            .chain(["c.png", "c.jpg", "d.png", "e.png", "f.png"].map(|name| {
                let (letter, kind) = name.split_once('.').unwrap();
                format!("{}.{kind}", letter.repeat(24))
            }))
        {
            let path = at(&name);
            assert_eq!(
                shown.line("show_image", path.to_str().unwrap(), ""),
                None,
                "{name}"
            );
        }
        assert_eq!(shown.line("show_image", &elsewhere[0], ""), None);
        assert_eq!(shown.line("show_image", "", ""), None);
        assert!(shown.line("show_image", &files[0], "").is_some());
    }

    #[test]
    fn a_reply_shows_four_with_captions_of_one_plain_line() {
        let (folder, files) = kept("abcde");
        let mut shown = Shown::new(folder.path().into());
        let long = "x".repeat(LONGEST_CAPTION + 1);
        let captions = [
            ("Cat\0meme\n", "Catmeme"),
            ("\u{7}", NO_CAPTION),
            ("", NO_CAPTION),
        ];
        let captions = captions.into_iter().chain([(&*long, &long[1..])]);
        for (file, (said, told)) in files.iter().zip(captions) {
            let line = shown.line("show_image", file, said).unwrap();
            assert_eq!(line["caption"], told);
        }
        assert_eq!(shown.line("show_image", &files[4], ""), None);
    }

    /// A picture can name the program, the device or the person that made it.
    #[test]
    fn nothing_but_the_picture_itself_is_handed_over() {
        let (folder, files) = kept("a");
        let end = DOT.len() - 12; // before its last chunk
        let mut named = DOT[..end].to_vec();
        let mut chunk = b"tEXtAuthor\0somebody".to_vec();
        let mut check = flate2::Crc::new();
        check.update(&chunk);
        named.extend(u32::try_from(chunk.len() - 4).unwrap().to_be_bytes());
        chunk.extend(check.sum().to_be_bytes());
        named.extend(chunk);
        named.extend(&DOT[end..]);
        fs::write(&files[0], &named).unwrap();
        let mut shown = Shown::new(folder.path().into());
        let line = shown.line("show_image", &files[0], "").unwrap();
        let sent = BASE64_STANDARD.decode(line["shown_image"].as_str().unwrap());
        assert!(!sent.unwrap().windows(8).any(|part| part == b"somebody"));
    }
}
