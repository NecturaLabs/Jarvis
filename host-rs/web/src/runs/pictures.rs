//! The pictures that wait for their message, in a folder for each account that no sandbox sees. The
//! Python server gives them to the model and takes them in, too (`webchat/images.py`).

use std::{
    fs, io,
    path::{Path, PathBuf},
    time::{Duration, SystemTime},
};

use jarvis_pictures::{PICTURE, Picture};

use super::files;
use crate::store::{hex, random};

/// How long one waits.
const LONGEST: Duration = Duration::from_secs(PICTURE.at("waiting_seconds").whole() as u64);
/// How many of an account wait, and their bytes.
const MOST: usize = PICTURE.at("waiting").whole();
const MOST_BYTES: u64 = PICTURE.at("waiting_bytes").whole() as u64;
const KINDS: [(&str, &str); 2] = [("image/png", "png"), ("image/jpeg", "jpg")];

struct Waiting {
    since: SystemTime,
    bytes: u64,
    file: PathBuf,
}

/// Keeps a picture until its message is sent, and gives its ID. The oldest make room for it: `None`
/// when that is not enough. `root` is the service's state folder.
pub fn keep(root: &Path, profile: &str, picture: &Picture) -> anyhow::Result<Option<String>> {
    sweep(root);
    let folder = root.join("uploads").join(profile);
    let Some(mut room) = MOST_BYTES.checked_sub(picture.bytes.len() as u64) else {
        return Ok(None);
    };
    let mut waiting = waiting(&folder);
    waiting.sort_by(|one, other| (other.since, &other.file).cmp(&(one.since, &one.file)));
    for (newer, one) in waiting.iter().enumerate() {
        let left = room.checked_sub(one.bytes);
        room = left.unwrap_or_default();
        if newer + 1 >= MOST || left.is_none() {
            let _ = files::remove(&one.file); // one that stays does no harm
        }
    }
    let id = hex(&random::<16>()?);
    let kind = KINDS.iter().find(|(mime, _)| *mime == picture.mime);
    let kind = kind.map_or("png", |(_, kind)| kind);
    files::write(&folder.join(&id).with_extension(kind), &picture.bytes)?;
    Ok(Some(id))
}

/// Deletes what waited too long, of any account, and the folders with nothing left in them.
pub fn sweep(root: &Path) {
    let folders = fs::read_dir(root.join("uploads"));
    for folder in folders.into_iter().flatten().flatten() {
        if !folder.file_type().is_ok_and(|kind| kind.is_dir()) {
            continue;
        }
        let folder = folder.path();
        for one in files_in(&folder, |kind| is_picture(kind) || kind == "tmp") {
            if one.since.elapsed().is_ok_and(|age| age > LONGEST) {
                let _ = files::remove(&one.file); // the next upload tries again
            }
        }
        let _ = fs::remove_dir(&folder);
    }
}

fn waiting(folder: &Path) -> Vec<Waiting> {
    files_in(folder, is_picture)
}

fn is_picture(kind: &str) -> bool {
    KINDS.iter().any(|(_, known)| *known == kind)
}

/// The files of a folder whose name ends in what `is_wanted` says.
fn files_in(folder: &Path, is_wanted: impl Fn(&str) -> bool) -> Vec<Waiting> {
    let read = |file: io::Result<fs::DirEntry>| {
        let file = file.ok()?;
        let info = file.metadata().ok()?; // of a link itself
        let path = file.path();
        let is_one = info.is_file() && is_wanted(path.extension()?.to_str()?);
        is_one.then_some(Waiting {
            since: info.modified().ok()?,
            bytes: info.len(),
            file: path,
        })
    };
    let files = fs::read_dir(folder).into_iter().flatten();
    files.filter_map(read).collect()
}

/// Whether each of an account's pictures is there. `root` is the service's state folder.
pub fn are_there(root: &Path, profile: &str, ids: &[String]) -> bool {
    let folder = root.join("uploads").join(profile);
    ids.iter().all(|id| {
        KINDS.iter().any(|(_, kind)| {
            let file = folder.join(id).with_extension(kind).symlink_metadata();
            file.is_ok_and(|file| {
                let age = file.modified().ok().and_then(|at| at.elapsed().ok());
                file.is_file() && age.is_none_or(|age| age < LONGEST)
            })
        })
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn picture(bytes: usize) -> Picture {
        Picture {
            mime: "image/jpeg",
            bytes: vec![1; bytes],
            width: 1,
            height: 1,
        }
    }

    #[test]
    fn the_oldest_make_room_and_what_waited_too_long_goes() {
        let root = super::super::files::Scratch::new();
        let uploads = root.0.join("uploads");
        let kept = || waiting(&uploads.join("p"));
        let old = |file: &Path, by: Duration| {
            let file = fs::File::open(file).unwrap();
            file.set_modified(SystemTime::now() - by).unwrap();
        };
        let first = keep(&root.0, "p", &picture(1)).unwrap().unwrap();
        assert!(are_there(&root.0, "p", std::slice::from_ref(&first)));
        let first = uploads.join("p").join(first).with_extension("jpg");
        old(&first, Duration::from_secs(60));
        for _ in 1..MOST {
            keep(&root.0, "p", &picture(1)).unwrap().unwrap();
        }
        assert_eq!(kept().len(), MOST);
        assert!(first.exists());
        keep(&root.0, "p", &picture(1)).unwrap().unwrap();
        assert_eq!(kept().len(), MOST);
        assert!(!first.exists());

        let most = usize::try_from(MOST_BYTES).unwrap();
        assert!(keep(&root.0, "p", &picture(most + 1)).unwrap().is_none());
        assert_eq!(kept().len(), MOST);
        keep(&root.0, "p", &picture(most)).unwrap().unwrap();
        assert_eq!(kept().len(), 1);

        // Another account's upload sweeps, and what is no picture stays.
        old(&kept()[0].file, LONGEST + Duration::from_secs(1));
        fs::create_dir(uploads.join("empty")).unwrap();
        fs::create_dir(uploads.join("other")).unwrap();
        fs::write(uploads.join("other/notes.txt"), "x").unwrap();
        old(&uploads.join("other/notes.txt"), 2 * LONGEST);
        // What a picture is called until all of it is written, by either server.
        for half in ["a.png.12.tmp", ".b.jpg.x1.tmp", "c.png.13.tmp"] {
            fs::write(uploads.join("other").join(half), "x").unwrap();
        }
        old(&uploads.join("other/a.png.12.tmp"), 2 * LONGEST);
        old(&uploads.join("other/.b.jpg.x1.tmp"), 2 * LONGEST);
        keep(&root.0, "q", &picture(1)).unwrap().unwrap();
        let mut left: Vec<_> = fs::read_dir(&uploads)
            .unwrap()
            .map(|one| one.unwrap().file_name())
            .collect();
        left.sort();
        assert_eq!(left, ["other", "q"]);
        let left = fs::read_dir(uploads.join("other")).unwrap();
        let mut left: Vec<_> = left.map(|one| one.unwrap().file_name()).collect();
        left.sort();
        assert_eq!(left, ["c.png.13.tmp", "notes.txt"]);
    }

    #[test]
    fn a_picture_is_there_for_a_day_as_a_file_of_its_own() {
        let root = super::super::files::Scratch::new();
        let folder = root.0.join("uploads").join("p");
        fs::create_dir_all(&folder).unwrap();
        let is_there = |id: &str| are_there(&root.0, "p", &["a".to_owned(), id.to_owned()]);
        for name in ["a.png", "b.jpg", "c.png", "d.txt"] {
            fs::write(folder.join(name), "x").unwrap();
        }
        let old = fs::File::open(folder.join("c.png")).unwrap();
        old.set_modified(SystemTime::now() - LONGEST).unwrap();
        std::os::unix::fs::symlink(folder.join("a.png"), folder.join("e.png")).unwrap();
        assert!(is_there("b"));
        assert!(!["c", "d", "e", "f"].into_iter().any(is_there));
        assert!(are_there(&root.0, "q", &[]));
    }
}
