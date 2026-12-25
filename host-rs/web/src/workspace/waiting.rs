//! Files that wait for their message, in the account's own workspace and nowhere else on this computer. They
//! are no files of the workspace until the message is sent.

use std::{
    io::{self, Write as _},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use rustix::fs::{FileType, Mode, OFlags, Stat};
use serde_json::{Map, Value, json};
use unicode_normalization::UnicodeNormalization as _;

use super::{Done, PATH_MARKS, Wrong, is_hidden, kind, map};
use crate::{
    engine::scratch::made,
    store::{hex, inside::Inside, random},
    words::strip,
};

pub const FOLDER: &str = ".uploads";
/// Where the files of a sent message are.
const KEPT: &str = "attachments";
/// How long one waits.
const LONGEST: Duration = Duration::from_secs(24 * 60 * 60);
/// How many wait. More make the oldest go.
const MOST: usize = 30;
const LONGEST_NAME: usize = 120;
/// How many files of one name there may be.
const MOST_ALIKE: usize = 1000;
/// Letters of an ID, with a space before the name.
const ID: usize = 32;

/// The name under which a file is kept, whatever its own is.
pub fn name(typed: &str) -> String {
    let last = typed.rsplit(['/', '\\']).next().unwrap_or_default();
    let plain = last.nfc().map(|letter| {
        let is_odd = is_hidden(letter) || PATH_MARKS.contains(&letter);
        if is_odd { '_' } else { letter }
    });
    let plain: String = plain.collect();
    let plain = strip(&plain).trim_end_matches(['.', ' ']);
    if plain.is_empty() {
        return "file".to_owned();
    }
    let (stem, ending) = split(plain);
    let room = LONGEST_NAME - ending.chars().count();
    let stem: String = stem.chars().take(room).collect();
    format!("{stem}{ending}")
}

/// A name and its ending, which has no more than a few letters.
fn split(name: &str) -> (&str, &str) {
    let at = name
        .rfind('.')
        .filter(|at| *at > 0 && name.len() - at <= 16);
    name.split_at(at.unwrap_or(name.len()))
}

/// Keeps a file until its message is sent.
pub fn keep(root: &Inside, name: &str, bytes: &[u8]) -> Done<Map<String, Value>> {
    let folder = made(root, FOLDER)?;
    sweep(&folder, MOST - 1)?;
    let id = hex(&random::<16>().map_err(|_| Wrong::Io)?);
    let staged = format!("{id} {name}");
    let flags = OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL;
    let mut file = folder.file_with(&staged, flags, Mode::RUSR | Mode::WUSR)?;
    if let Err(error) = file.write_all(bytes).and_then(|()| file.sync_all()) {
        let _ = folder.remove(&staged); // a full disk
        return Err(error.into());
    }
    Ok(map(json!({"file": id, "name": name, "size": bytes.len()})))
}

/// Deletes one that nobody wants to send any more.
pub fn drop_one(root: &Inside, id: &str) -> Done<()> {
    let folder = made(root, FOLDER)?;
    match all(&folder)?.into_iter().find(|one| one.is(id)) {
        Some(one) => Ok(folder.remove(&one.name)?),
        None => Ok(()),
    }
}

/// Puts the files of a message where its reader finds them, and gives their paths. All of them or none.
pub fn take(root: &Inside, ids: &[String]) -> Done<Vec<String>> {
    if ids.is_empty() {
        return Ok(Vec::new());
    }
    let folder = made(root, FOLDER)?;
    let waiting = all(&folder)?;
    let wanted = ids.iter().map(|id| waiting.iter().find(|one| one.is(id)));
    let wanted: Vec<_> = wanted.collect::<Option<_>>().ok_or(Wrong::Io)?;
    let kept = root.folder(KEPT)?;
    let mut paths = Vec::new();
    for one in wanted {
        match put(&folder, &one.name, &kept) {
            Ok(name) => paths.push(format!("{KEPT}/{name}")),
            Err(wrong) => {
                give_back(root, &paths);
                return Err(wrong);
            }
        }
    }
    Ok(paths)
}

/// Takes back what `take` did for a message that was not taken in. The files still wait.
pub fn give_back(root: &Inside, paths: &[String]) {
    let Ok(kept) = root.step(KEPT) else { return };
    for name in paths.iter().filter_map(|path| path.rsplit('/').next()) {
        let _ = kept.remove(name); // a file too many does no harm
    }
}

/// Forgets what waited for a message that is on its way.
pub fn sent(root: &Inside, ids: &[String]) {
    for id in ids {
        let _ = drop_one(root, id); // it goes after a day
    }
}

/// Gives a file its own name in the folder, or one with a number.
fn put(folder: &Inside, staged: &str, kept: &Inside) -> Done<String> {
    let own = &staged[ID + 1..];
    let (stem, ending) = split(own);
    for at in 1..=MOST_ALIKE {
        let name = match at {
            1 => own.to_owned(),
            at => format!("{stem} ({at}){ending}"),
        };
        match folder.link_to(staged, kept, &name) {
            Ok(()) => return Ok(name),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(error.into()),
        }
    }
    Err(Wrong::Exists)
}

struct Waiting {
    name: String,
    since: SystemTime,
}

impl Waiting {
    fn is(&self, id: &str) -> bool {
        id.len() == ID && self.name.starts_with(id)
    }
}

/// What waits, the newest first. Nothing else in the folder counts: commands can write there, too.
fn all(folder: &Inside) -> Done<Vec<Waiting>> {
    let mut all = Vec::new();
    for name in folder.names()? {
        let Ok(name) = String::from_utf8(name?) else {
            continue;
        };
        let is_one = name.as_bytes().get(ID) == Some(&b' ')
            && name.bytes().take(ID).all(|byte| byte.is_ascii_hexdigit());
        let info = folder.info(&name).ok();
        let info = info.filter(|info| is_one && kind(info) == FileType::RegularFile);
        if let Some(info) = info {
            let since = changed(&info);
            all.push(Waiting { name, since });
        }
    }
    all.sort_by(|one, other| (other.since, &other.name).cmp(&(one.since, &one.name)));
    Ok(all)
}

fn changed(info: &Stat) -> SystemTime {
    let seconds = u64::try_from(info.st_mtime).unwrap_or_default();
    let nanos = u32::try_from(info.st_mtime_nsec).unwrap_or_default();
    UNIX_EPOCH + Duration::new(seconds, nanos)
}

/// Deletes what waited too long, and the oldest but `most`.
fn sweep(folder: &Inside, most: usize) -> Done<()> {
    for (newer, one) in all(folder)?.iter().enumerate() {
        let is_old = one.since.elapsed().is_ok_and(|age| age > LONGEST);
        if is_old || newer >= most {
            folder.remove(&one.name)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use std::fs;

    use super::*;

    #[test]
    fn a_name_is_kept_as_far_as_it_can_be() {
        for (typed, kept) in [
            ("Q3 report.pdf", "Q3 report.pdf"),
            ("דוח.xlsx", "דוח.xlsx"),
            (".env", ".env"),
            ("../../etc/passwd", "passwd"),
            ("C:\\a\\b.txt", "b.txt"),
            ("a\u{202e}fdp.exe", "a_fdp.exe"),
            ("a\nb.md ", "a_b.md"),
            ("..", "file"),
            ("", "file"),
        ] {
            assert_eq!(name(typed), kept, "{typed:?}");
        }
        let long = name(&format!("{}.tar.gz", "a".repeat(300)));
        assert_eq!(long.len(), LONGEST_NAME);
        assert!(long.ends_with("a.gz") || long.ends_with(".gz"));
    }

    #[test]
    fn files_wait_apart_until_their_message_is_sent() {
        let place = tempfile::tempdir().unwrap();
        let root = Inside::root(place.path()).unwrap();
        let id = |name: &str| {
            let kept = keep(&root, name, name.as_bytes()).unwrap();
            kept["file"].as_str().unwrap().to_owned()
        };
        let ids = [id("a.txt"), id("b.txt")];
        assert!(!place.path().join(KEPT).exists());
        let there = |path: &str| fs::read_to_string(place.path().join(path)).unwrap();
        let paths = take(&root, &ids).unwrap();
        assert_eq!(paths, ["attachments/a.txt", "attachments/b.txt"]);
        // The message was not taken in, so they can be sent again.
        give_back(&root, &paths);
        assert!(!place.path().join("attachments/a.txt").exists());
        assert_eq!(take(&root, &ids).unwrap(), paths);
        sent(&root, &ids);
        assert_eq!(there("attachments/b.txt"), "b.txt");
        assert_eq!(take(&root, &ids), Err(Wrong::Io));
        // One that is there already stays as it is.
        let again = [id("a.txt")];
        assert_eq!(take(&root, &again).unwrap(), ["attachments/a (2).txt"]);
        // One of several is gone: none is taken.
        let (one, gone) = (id("c.txt"), "0".repeat(32));
        assert_eq!(take(&root, &[one.clone(), gone]), Err(Wrong::Io));
        assert!(!place.path().join("attachments/c.txt").exists());
        drop_one(&root, &one).unwrap();
        assert_eq!(take(&root, &[one]), Err(Wrong::Io));
    }

    #[test]
    fn what_nobody_sent_goes_and_no_link_leads_out() {
        let place = tempfile::tempdir().unwrap();
        let away = tempfile::tempdir().unwrap();
        fs::write(away.path().join("secret"), "secret").unwrap();
        let root = Inside::root(place.path()).unwrap();
        // A command put links where the folders and a file are to be.
        let uploads = place.path().join(FOLDER);
        std::os::unix::fs::symlink(away.path(), &uploads).unwrap();
        let first = keep(&root, "a.txt", b"a").unwrap();
        assert!(uploads.symlink_metadata().unwrap().is_dir());
        assert_eq!(fs::read_dir(away.path()).unwrap().count(), 1);
        let stolen = "1".repeat(32);
        let link = uploads.join(format!("{stolen} secret"));
        std::os::unix::fs::symlink(away.path().join("secret"), link).unwrap();
        assert_eq!(take(&root, &[stolen]), Err(Wrong::Io));
        std::os::unix::fs::symlink(away.path(), place.path().join(KEPT)).unwrap();
        let ids = [first["file"].as_str().unwrap().to_owned()];
        assert!(take(&root, &ids).is_err());
        assert_eq!(fs::read_dir(away.path()).unwrap().count(), 1);

        let old = fs::read_dir(&uploads)
            .unwrap()
            .map(|one| one.unwrap().path());
        let old = { old }.find(|one| !one.is_symlink()).unwrap();
        let long_ago = SystemTime::now() - 2 * LONGEST;
        fs::File::open(&old)
            .unwrap()
            .set_modified(long_ago)
            .unwrap();
        for _ in 0..MOST + 3 {
            keep(&root, "b.txt", b"b").unwrap();
        }
        assert!(!old.exists());
        assert_eq!(all(&made(&root, FOLDER).unwrap()).unwrap().len(), MOST);
    }
}
