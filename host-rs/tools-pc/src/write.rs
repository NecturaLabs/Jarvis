//! Writes the user's text files.
//!
//! A write is bound first: to the path that its own leads to, the folders it makes and, for one that
//! changes a file, that very file. It is refused when any of these no longer holds. A file is never
//! written through a link, and never replaced by accident.
//!
//! The caller stops waiting for a write after a while and says that it may have been made. So a write
//! has a time of its own, long before that, after which it changes nothing. It is looked at right before
//! each change. What can still come late is only a change that the system has begun by then.

use std::{
    ffi::OsStr,
    fmt::Write as _,
    fs::{self, File},
    io::{self, Read as _, Write as _},
    os::{
        fd::{AsFd, OwnedFd},
        unix::fs::{FileExt as _, MetadataExt as _, PermissionsExt as _},
    },
    path::{Component, Path, PathBuf},
};

use jarvis_system::{
    file::is_swapped,
    target::{self, State, enter},
    until::Until,
};
use rustix::{
    fs::{CWD, Mode, OFlags, openat},
    io::Errno,
    process::{getegid, geteuid, getgroups},
};
use serde::{Deserialize, Serialize};

use crate::{
    facts::say,
    failed::Failed,
    files::Files,
    found::Found,
    log,
    names::text,
    plaintext::{Encoding, LOOKED_AT, has_broken_start, preview},
    workspace,
};

const FILE: Mode = Mode::from_raw_mode(0o644);

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum How {
    #[default]
    Create,
    Replace,
    Append,
    Edit,
}

#[derive(Debug, Deserialize)]
pub struct Write {
    path: String,
    content: String,
    #[serde(default)]
    mode: How,
    #[serde(default)]
    find: String,
    /// What it was bound to.
    #[serde(default)]
    new_folders: usize,
    old_size: Option<i64>,
    old_file: Option<[i64; 3]>,
    /// Until when it may be made. Without it, it is too late.
    #[serde(default)]
    until: Until,
}

/// What a write is bound to, for its next step.
#[derive(Debug, Serialize)]
pub struct Bound {
    path: String,
    mode: How,
    new_folders: usize,
    /// The file it changes, or nothing where there is none.
    #[serde(flatten)]
    old: Option<Old>,
}

#[derive(Debug, Serialize)]
struct Old {
    old_size: Option<i64>,
    old_file: Option<[i64; 3]>,
}

/// The file a write goes to, by its name in its open folder.
struct Target<'a> {
    at: target::Target<'a>,
    shown: &'a str,
}

/// Why nothing was written: in words, or as the system says it.
enum No {
    Said(Failed),
    System(io::Error),
}

impl From<Failed> for No {
    fn from(failed: Failed) -> Self {
        Self::Said(failed)
    }
}

impl From<io::Error> for No {
    fn from(error: io::Error) -> Self {
        Self::System(error)
    }
}

impl From<Errno> for No {
    fn from(error: Errno) -> Self {
        Self::System(error.into())
    }
}

/// The words for what the system part says of the file at `shown`.
fn told(no: target::No, shown: &str) -> No {
    match no {
        target::No::Changed => self::no("changed", shown).into(),
        target::No::Linked => self::no("linked", shown).into(),
        target::No::Late => self::no("late", shown).into(),
        target::No::System(error) => No::System(error),
    }
}

fn no(what: &str, shown: &str) -> Failed {
    Failed::new(say("written", what, &[("path", shown)]))
}

/// The same with what to do instead.
fn no_but(what: &str, note: &str, shown: &str) -> Failed {
    no(what, shown).note(say("written", note, &[]))
}

impl Files {
    /// Finds out where a write would go. A path that is not text gives nothing: it cannot be sent.
    pub fn bind(&self, asked: &Write) -> Result<Option<Bound>, Failed> {
        let path = self.boundary.writable(&asked.path)?;
        let shown = self.boundary.show(&path);
        let found = fs::metadata(&path).ok();
        if let Some(found) = &found {
            if !found.is_file() {
                return Err(no("not_regular", &shown));
            }
            if asked.mode == How::Create {
                return Err(no_but("exists", "exists_note", &shown));
            }
            if !may_write(found) {
                return Err(no("read_only", &shown));
            }
        }
        let above = path.ancestors().skip(1);
        let new_folders = above.take_while(|folder| !folder.exists()).count();
        let mut old = None;
        if matches!(asked.mode, How::Replace | How::Edit) {
            let single = self.single(&path);
            let found = fs::symlink_metadata(&path).ok();
            if found
                .as_ref()
                .is_some_and(|found| single && found.nlink() > 1)
            {
                return Err(no("linked", &shown));
            }
            let found = found.as_ref().map(State::from);
            if asked.mode == How::Edit {
                if found.is_none() {
                    return Err(no_but("nothing_to_edit", "nothing_to_edit_note", &shown));
                }
                let now = self.old_text(CWD, path.as_os_str(), None, single, &shown)?;
                edited(&now, asked, &shown)?;
            }
            old = Some(Old {
                old_size: found.map(|found| found.size),
                old_file: found.map(|found| found.identity),
            });
        }
        let Some(path) = path.to_str().map(str::to_owned) else {
            return Ok(None);
        };
        Ok(Some(Bound {
            path,
            mode: asked.mode,
            new_folders,
            old,
        }))
    }

    /// Writes a file, if all that the write was bound to still holds.
    pub fn write(&self, asked: &Write) -> Result<Found, Failed> {
        let path = PathBuf::from(&asked.path);
        let again = self.boundary.writable(&asked.path)?;
        let shown = self.boundary.show(&path);
        if again != path {
            return Err(no("changed", &shown));
        }
        self.wrote(asked, &path, &shown).map_err(|why| match why {
            No::Said(failed) => failed,
            No::System(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                no_but("exists", "exists_note", &shown)
            }
            No::System(error) => {
                log::error("write", error);
                no("failed", &shown)
            }
        })?;
        let name = shown.rsplit('/').next().unwrap_or_default();
        let done = match asked.mode {
            How::Create => "created",
            How::Replace => "replaced",
            How::Append => "appended",
            How::Edit => "edited",
        };
        let sentence = say("written", done, &[("name", name)]);
        let (full, link) = (text(path.as_os_str()), link(&path));
        Ok(Found {
            text: sentence.clone(),
            spoken: sentence,
            note: say("written", "where", &[("path", &full), ("link", &link)]),
            ..Found::default()
        })
    }

    fn wrote(&self, asked: &Write, path: &Path, shown: &str) -> Result<(), No> {
        if asked.until.is_over() {
            return Err(no("late", shown).into());
        }
        let judged = self.workspace(path, asked.until, shown)?;
        let (Some(within), Some(name)) = (path.parent(), path.file_name()) else {
            return Err(no("changed", shown).into());
        };
        let folder = self.open(within, asked.new_folders, judged, asked.until, shown)?;
        let old = asked.old_size.zip(asked.old_file);
        let at = target::Target {
            folder,
            name,
            single: self.single(path),
            old: old.map(|(size, identity)| State { size, identity }),
            rights: FILE,
            until: asked.until,
        };
        let target = Target { at, shown };
        let mut content = asked.content.clone();
        match asked.mode {
            How::Edit => {
                let at = &target.at;
                let now = self.old_text(&at.folder, name, Some(at.old), at.single, shown)?;
                content = edited(&now, asked, shown)?;
            }
            // Text that is added may end anywhere, a whole file ends its last line.
            How::Create | How::Replace if !content.is_empty() && !content.ends_with('\n') => {
                content.push('\n');
            }
            _ => {}
        }
        match asked.mode {
            How::Create => target.create(&content),
            How::Append => target.append(&content, self.limits.read_bytes),
            How::Replace | How::Edit => target.replace(&content, || Ok(())),
        }
    }

    /// Judges the workspace again before a write into it, and makes it if it is gone. Gives back which
    /// folder it is.
    fn workspace(
        &self,
        path: &Path,
        until: Until,
        shown: &str,
    ) -> Result<Option<(u64, u64)>, Failed> {
        let boundary = &self.boundary;
        let (Some(given), Some(folder)) = (&boundary.workspace_given, &boundary.workspace) else {
            return Ok(None);
        };
        if !boundary.in_workspace(path) {
            return Ok(None);
        }
        let moved = || {
            let moved = crate::path::real(given) != *folder;
            moved.then(|| say("workspace", "moved", &[]))
        };
        let mut why = workspace::problem(given, false).or_else(moved);
        if why.is_none() {
            if until.is_over() {
                return Err(no("late", shown));
            }
            why = workspace::problem(given, true);
        }
        if let Some(why) = why {
            return Err(unsafe_workspace(shown, &why));
        }
        match fs::symlink_metadata(given) {
            Ok(found) => Ok(Some((found.dev(), found.ino()))),
            Err(_) => Err(unsafe_workspace(shown, &say("workspace", "unread", &[]))),
        }
    }

    /// Opens a folder one name at a time, following no link. The last `new` of them may be missing and
    /// are made. The workspace on the way must be the one that was `judged`.
    fn open(
        &self,
        folder: &Path,
        new: usize,
        judged: Option<(u64, u64)>,
        until: Until,
        shown: &str,
    ) -> Result<OwnedFd, No> {
        let changed = |why: target::No| match why {
            target::No::System(error)
                if Errno::from_io_error(&error)
                    .is_some_and(|error| error == Errno::NOENT || is_swapped(error)) =>
            {
                no("changed", shown).into()
            }
            why => told(why, shown),
        };
        let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
        let names: Vec<_> = folder
            .components()
            .filter(|part| *part != Component::RootDir)
            .collect();
        let workspace = self.boundary.workspace.as_ref();
        let mut open = openat(CWD, "/", flags, Mode::empty())?;
        let mut way = PathBuf::from("/");
        for (index, name) in names.iter().enumerate() {
            let name = name.as_os_str();
            way.push(name);
            let make = (index + new >= names.len()).then_some(until);
            open = enter(&open, name, make).map_err(changed)?;
            if let Some(judged) = judged.filter(|_| workspace == Some(&way)) {
                let folder = File::from(open);
                let found = folder.metadata()?;
                let why = if (found.dev(), found.ino()) == judged {
                    workspace::problem_with(&found)
                } else {
                    Some(say("workspace", "another", &[]))
                };
                if let Some(why) = why {
                    return Err(unsafe_workspace(shown, &why).into());
                }
                open = folder.into();
            }
        }
        Ok(open)
    }

    /// The text of the file an edit changes. When it is `bound`, it must be that very one.
    fn old_text(
        &self,
        folder: impl AsFd,
        name: &OsStr,
        bound: Option<Option<State>>,
        single: bool,
        shown: &str,
    ) -> Result<String, Failed> {
        let unread = |error: io::Error| {
            log::error("read", error);
            no("unread", shown)
        };
        let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
        let file = openat(folder, name, flags, Mode::empty());
        let file = File::from(file.map_err(|error| unread(error.into()))?);
        let found = file.metadata().map_err(unread)?;
        if !found.is_file() || bound.is_some_and(|bound| bound != Some(State::from(&found))) {
            return Err(no("changed", shown));
        }
        if single && found.nlink() > 1 {
            return Err(no("linked", shown));
        }
        let most = self.limits.read_bytes;
        if found.len() > most {
            return Err(no("too_long", shown));
        }
        let mut data = Vec::new();
        file.take(most + 1).read_to_end(&mut data).map_err(unread)?;
        String::from_utf8(data).map_err(|_| no("not_utf8", shown))
    }
}

fn unsafe_workspace(shown: &str, why: &str) -> Failed {
    let with = [("path", shown), ("why", why)];
    Failed::new(say("written", "workspace", &with))
}

/// Whether a file's own rights let this user write to it. The system lets some write all the same,
/// and a file is replaced by another, which needs no right to write to it.
fn may_write(found: &fs::Metadata) -> bool {
    let mode = found.permissions().mode();
    let ours = |group: u32| {
        let groups = getgroups().unwrap_or_default();
        getegid().as_raw() == group || groups.iter().any(|ours| ours.as_raw() == group)
    };
    let own = found.uid() == geteuid().as_raw();
    lets_write(mode, own, !own && ours(found.gid()))
}

/// Whether `mode` lets its owner (`own`), else a member of its group, else anyone write.
const fn lets_write(mode: u32, own: bool, member: bool) -> bool {
    let right = if own {
        0o200
    } else if member {
        0o020
    } else {
        0o002
    };
    mode & right != 0
}

/// The text with the one passage that `find` gives changed.
fn edited(now: &str, asked: &Write, shown: &str) -> Result<String, Failed> {
    let find = &*asked.find;
    if find.is_empty() {
        return Err(no("no_find", shown).passage());
    }
    let Some(at) = now.find(find) else {
        return Err(no("not_found", shown).passage());
    };
    let next = at + find.chars().next().map_or(1, char::len_utf8);
    if now[next..].contains(find) {
        return Err(no("not_once", shown).passage());
    }
    Ok([&now[..at], &asked.content, &now[at + find.len()..]].concat())
}

impl Target<'_> {
    fn replace(&self, content: &str, written: impl FnOnce() -> io::Result<()>) -> Result<(), No> {
        let done = self.at.replace(content.as_bytes(), written);
        done.map_err(|why| told(why, self.shown))
    }

    fn in_time(&self) -> Result<(), No> {
        self.at.in_time().map_err(|why| told(why, self.shown))
    }

    fn create(&self, content: &str) -> Result<(), No> {
        self.fill_new(content.as_bytes())
    }

    fn fill_new(&self, content: &[u8]) -> Result<(), No> {
        let done = self.at.create(content);
        done.map_err(|why| told(why, self.shown))
    }

    /// Adds to a file in the encoding that it is in.
    fn append(&self, content: &str, most: u64) -> Result<(), No> {
        let alone = self.at.alone();
        let _alone = alone.map_err(|why| told(why, self.shown))?;
        let mut file = match self.open(OFlags::RDWR | OFlags::APPEND) {
            Err(No::System(error)) if error.kind() == io::ErrorKind::NotFound => {
                return self.fill_new(content.as_bytes());
            }
            file => file?,
        };
        let found = self.checked(&file)?;
        let said = |what: &str| {
            let words = say("append", what, &[]);
            Err(Failed::new(format!("{} {words}", self.shown)).into())
        };
        let mut start = vec![0; LOOKED_AT];
        let read = read_at(&file, &mut start, 0)?;
        start.truncate(read);
        let Some(encoding) = Encoding::of(&start) else {
            return said("unsupported");
        };
        if encoding == Encoding::Utf8 {
            if has_broken_start(&start, read as u64 >= found.len()) {
                return said("unsupported");
            }
        } else {
            if found.len() > most {
                return said("large");
            }
            let mut old = vec![0; usize::try_from(found.len()).unwrap_or_default()];
            let read = read_at(&file, &mut old, 0)?;
            let whole = read == old.len() && preview(&old, true).is_some();
            if !whole || State::from(&file.metadata()?) != State::from(&found) {
                return said("utf16");
            }
        }
        let content = encoding.written(content);
        self.in_time()?;
        Ok(file.write_all(&content)?)
    }

    fn open(&self, how: OFlags) -> Result<File, No> {
        let flags = OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
        Ok(openat(&self.at.folder, self.at.name, flags | how, FILE)?.into())
    }

    /// Looks at the open file itself: what has its name now may be another.
    fn checked(&self, file: &File) -> Result<fs::Metadata, No> {
        let found = file.metadata()?;
        let what = match () {
            () if !found.is_file() => "not_regular",
            () if self.at.single && found.nlink() > 1 => "linked",
            () => return Ok(found),
        };
        let words = say("append", what, &[]);
        Err(Failed::new(format!("{} {words}", self.shown)).into())
    }
}

fn read_at(file: &File, into: &mut [u8], from: u64) -> io::Result<usize> {
    let mut read = 0;
    while read < into.len() {
        match file.read_at(&mut into[read..], from + read as u64)? {
            0 => break,
            more => read += more,
        }
    }
    Ok(read)
}

/// `Path.as_uri`.
fn link(path: &Path) -> String {
    let mut link = String::from("file://");
    for byte in path.as_os_str().as_encoded_bytes() {
        match byte {
            b'a'..=b'z' | b'A'..=b'Z' | b'0'..=b'9' | b'_' | b'.' | b'-' | b'~' | b'/' => {
                link.push((*byte).into());
            }
            _ => {
                let _ = write!(link, "%{byte:02X}");
            }
        }
    }
    link
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::{fs::Permissions, time::Duration};

    use serde_json::{Value, json};

    use super::*;
    use crate::home::{Home, asked, names};

    const MINUTE: Duration = Duration::from_secs(60);

    fn bound(home: &Home, mut args: Value) -> Write {
        let bound = home.bind(&asked(args.clone())).unwrap().unwrap();
        let bound = serde_json::to_value(bound).unwrap();
        args["until"] = json!(Until::after(MINUTE));
        args.as_object_mut()
            .unwrap()
            .extend(bound.as_object().unwrap().clone());
        asked(args)
    }

    fn why(done: Result<impl Sized, No>) -> String {
        match done {
            Err(No::Said(failed)) => failed.text,
            Err(No::System(error)) => error.to_string(),
            Ok(_) => "done".to_owned(),
        }
    }

    #[test]
    fn only_the_right_that_applies_to_this_user_lets_them_write() {
        for (mode, own, member, may) in [
            (0o644, true, true, true),
            (0o444, true, true, false),
            (0o464, true, true, false), // the owner's own right decides, not the group's
            (0o464, false, true, true),
            (0o446, false, true, false), // the group's decides for a member, not everyone's
            (0o446, false, false, true),
            (0o664, false, false, false),
        ] {
            assert_eq!(
                lets_write(mode, own, member),
                may,
                "{mode:o} {own} {member}"
            );
        }
    }

    #[test]
    fn a_folder_swapped_for_a_link_after_the_check_is_not_written_through() {
        let home = Home::new();
        home.put("notes/b.md", "");
        let write = bound(
            &home,
            json!({"path": "~/Documents/notes/new.md", "content": "x"}),
        );
        let path = home.boundary.writable(&write.path).unwrap();
        let away = home.swap("notes");
        assert!(why(home.wrote(&write, &path, "it")).contains("changed just before the write"));
        assert_eq!(names(&away), ["a.md"]);
    }

    #[test]
    fn the_workspace_is_judged_again_as_it_was_opened() {
        let home = Home::new();
        let workspace = home.at("Jarvis");
        fs::set_permissions(&workspace, Permissions::from_mode(0o700)).unwrap();
        let path = workspace.join("a.md");
        let until = Until::after(Duration::from_secs(1000));
        let judged = home.workspace(&path, until, "it").unwrap();
        assert!(judged.is_some());
        assert!(home.open(&workspace, 0, judged, until, "it").is_ok());

        fs::set_permissions(&workspace, Permissions::from_mode(0o777)).unwrap();
        let opened = home.open(&workspace, 0, judged, until, "it");
        assert!(why(opened).contains("written by other users"));

        fs::rename(&workspace, home.at("moved")).unwrap();
        fs::create_dir(&workspace).unwrap();
        fs::set_permissions(&workspace, Permissions::from_mode(0o700)).unwrap();
        let opened = home.open(&workspace, 0, judged, until, "it");
        assert!(why(opened).contains("not the folder it was"));
    }

    fn target<'a>(home: &Home, name: &'a str) -> Target<'a> {
        let found = fs::symlink_metadata(home.at(name)).unwrap();
        let at = target::Target {
            folder: File::open(home.at("")).unwrap().into(),
            name: name.as_ref(),
            single: true,
            old: Some(State::from(&found)),
            rights: FILE,
            until: Until::after(MINUTE),
        };
        Target { at, shown: name }
    }

    #[test]
    fn a_file_is_replaced_whole_or_not_at_all() {
        let home = Home::new();
        let path = home.put("todo.md", "old\n");
        fs::set_permissions(&path, Permissions::from_mode(0o755)).unwrap();
        let all = || names(&home.at(""));

        let target = target(&home, "todo.md");
        let full = || Err(Errno::NOSPC.into());
        assert!(why(target.replace("new\n", full)).contains("No space"));
        assert_eq!(fs::read_to_string(&path).unwrap(), "old\n");
        assert_eq!(all(), ["Jarvis", "todo.md"]);

        let newer = || fs::write(&path, "newer");
        assert!(why(target.replace("new\n", newer)).contains("changed just before"));
        assert_eq!(fs::read_to_string(&path).unwrap(), "newer");
        assert_eq!(all(), ["Jarvis", "todo.md"]);

        let target = self::target(&home, "todo.md");
        let rights = || {
            let all = all();
            let new = all.iter().find(|name| name.ends_with(".tmp")).unwrap();
            let mode = fs::metadata(home.at(new))?.permissions().mode();
            assert_eq!(
                mode & 0o777,
                0o644,
                "what replaces a file is never one to run"
            );
            Ok(())
        };
        assert_eq!(why(target.replace("new\n", rights)), "done");
        assert_eq!(fs::read_to_string(&path).unwrap(), "new\n");
        assert_eq!(all(), ["Jarvis", "todo.md"]);
    }

    /// Also when the time runs out while the new file is on its way to the disk.
    #[test]
    fn a_write_that_is_late_changes_nothing() {
        let home = Home::new();
        let path = home.put("todo.md", "old\n");
        let all = names(&home.at(""));
        // Not even for a moment.
        let changed = || fs::metadata(home.at("")).unwrap().modified().unwrap();
        let before = changed();
        for (name, mode) in [
            ("todo.md", "append"),
            ("todo.md", "replace"),
            ("new.md", "append"),
            ("new.md", "create"),
            ("in/a/new.md", "create"),
        ] {
            let args = json!({"path": format!("~/Documents/{name}"), "content": "x", "mode": mode});
            let mut write = bound(&home, args);
            write.until = Until::default();
            let failed = home.write(&write).unwrap_err();
            assert!(
                failed.text.contains("took too long"),
                "{mode}: {}",
                failed.text
            );
            assert_eq!(names(&home.at("")), all, "{mode}");
            assert_eq!(changed(), before, "{mode}");
        }

        fs::remove_dir(home.at("Jarvis")).unwrap();
        let args = json!({"path": "~/Documents/Jarvis/new.md", "content": "x"});
        let mut write = bound(&home, args);
        write.until = Until::default();
        assert!(home.write(&write).is_err());
        let workspace = home.workspace(&home.at("Jarvis/new.md"), write.until, "it");
        assert!(workspace.unwrap_err().text.contains("took too long"));
        assert!(!home.at("Jarvis").exists());
        fs::create_dir(home.at("Jarvis")).unwrap();

        let mut target = target(&home, "todo.md");
        target.at.until = Until::after(Duration::from_millis(50));
        let slow = || {
            std::thread::sleep(Duration::from_millis(100));
            Ok(())
        };
        assert!(why(target.replace("new\n", slow)).contains("took too long"));
        assert_eq!(fs::read_to_string(&path).unwrap(), "old\n");
        assert_eq!(names(&home.at("")), all);
    }

    #[test]
    fn a_new_file_never_takes_the_place_of_another() {
        let home = Home::new();
        let path = home.put("todo.md", "old\n");
        let target = target(&home, "todo.md");
        let failed = target.fill_new(b"new\n");
        assert!(
            matches!(failed, Err(No::System(error)) if error.kind() == io::ErrorKind::AlreadyExists)
        );
        assert_eq!(fs::read_to_string(&path).unwrap(), "old\n");
        assert_eq!(names(&home.at("")), ["Jarvis", "todo.md"]);

        let long = "n".repeat(255);
        let at = target::Target {
            name: long.as_ref(),
            ..target.at
        };
        let target = Target { at, shown: &long };
        assert_eq!(why(target.fill_new(b"new\n")), "done");
        assert_eq!(fs::read_to_string(home.at(&long)).unwrap(), "new\n");
        assert_eq!(names(&home.at("")).len(), 3);
    }

    #[test]
    fn what_replaces_a_file_is_private_until_it_has_the_same_rights() {
        let home = Home::new();
        home.put("todo.md", "old\n");
        let (_, file) = target(&home, "todo.md").at.beside(true).ok().unwrap();
        let mode = file.metadata().unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o600);
    }

    #[test]
    fn a_long_file_in_another_encoding_is_not_added_to() {
        let mut home = Home::new();
        home.files.limits.read_bytes = 10;
        let data: Vec<u8> = [0xff, 0xfe]
            .into_iter()
            .chain(Encoding::Utf16Little.written("long text"))
            .collect();
        fs::write(home.at("a.txt"), &data).unwrap();
        let args = json!({"path": "~/Documents/a.txt", "content": "x", "mode": "append"});
        let failed = home.write(&bound(&home, args)).unwrap_err();
        assert!(
            failed.text.contains("too large to check"),
            "{}",
            failed.text
        );
        assert_eq!(fs::read(home.at("a.txt")).unwrap(), data);
    }
}
