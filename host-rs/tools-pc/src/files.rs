//! Lists the user's folders and reads their files, within the [`Boundary`].
//!
//! A path is judged first and then opened without following a link, so that a folder swapped for one
//! in between is refused. So is a file under home or in the workspace with a second name on disk: that
//! name may be a secret's. This is seen at the open file. One whose second name went between its
//! opening and that look is read, as in Python.

use std::{
    ffi::{OsStr, OsString},
    io::{self, Read as _},
    os::{
        fd::{AsFd, OwnedFd},
        unix::{ffi::OsStrExt as _, fs::MetadataExt as _},
    },
    path::Path,
    time::{Duration, Instant},
};

use base64::{Engine as _, engine::general_purpose::STANDARD};
use jarvis_pictures::{PC_PIXELS, PICTURE, prepare_up_to};
use jarvis_system::{
    file::{Refusal, is_swapped, open_folder, open_regular},
    scope::Stop,
    target::{itself, kind},
};
use jarvis_tools_web::text::cut_inert;
use jiff::{Timestamp, tz::TimeZone};
use rustix::{
    fs::{AtFlags, Dir, FileType, statat},
    io::Errno,
};
use serde::Deserialize;

use crate::{
    apart::Limit,
    boundary::Boundary,
    facts::{FILES, Limits, say},
    failed::Failed,
    found::{Entry, Found, Row, listing, size},
    log,
    names::{Pattern, folded, text},
    path::Links,
    plaintext::{has_zero, lines, preview, without_end},
};

/// The starts of the picture files that the model can be shown.
const PICTURES: [&[u8]; 5] = [
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"BM",
];

/// A larger file is not looked at as a picture.
const PICTURE_BYTES: usize = PICTURE.at("pc_file_bytes").whole();

/// The file tools for one profile.
#[derive(Clone, Debug, Deserialize)]
pub struct Files {
    pub boundary: Boundary,
    /// Characters that one result may hold, without its heading and closing line.
    pub room: i64,
    /// Whether a picture that is read is shown to the model. Without it, reading one gives nothing.
    #[serde(default)]
    pub shows: bool,
    #[serde(skip, default = "limits")]
    pub limits: Limits,
}

fn limits() -> Limits {
    FILES.limits.clone()
}

#[derive(Debug, Deserialize)]
pub struct List {
    path: String,
    #[serde(default)]
    pattern: String,
    #[serde(default)]
    hidden: bool,
}

#[derive(Debug, Deserialize)]
pub struct Read {
    path: String,
    #[serde(default = "one")]
    from_line: usize,
    #[serde(default = "one")]
    from_char: usize,
}

fn one() -> usize {
    1
}

/// What an open folder holds, up to `most` of it, and whether there is more.
pub fn entries(folder: impl AsFd, most: usize) -> io::Result<(Vec<(OsString, FileType)>, bool)> {
    let mut found = Vec::new();
    for entry in Dir::read_from(folder)? {
        let entry = entry?;
        let name = entry.file_name().to_bytes();
        if matches!(name, b"." | b"..") {
            continue;
        }
        if found.len() == most {
            return Ok((found, true));
        }
        found.push((OsStr::from_bytes(name).to_owned(), entry.file_type()));
    }
    Ok((found, false))
}

/// Whether a name in an open folder is a folder, or a link to one.
fn leads_to_folder(folder: impl AsFd, name: &OsStr, kind: FileType) -> bool {
    match kind {
        FileType::Directory => true,
        FileType::Symlink | FileType::Unknown => statat(folder, name, AtFlags::empty())
            .is_ok_and(|found| self::kind(&found) == FileType::Directory),
        _ => false,
    }
}

/// 512 bytes, 1.2 kilobytes, 3.4 megabytes.
#[expect(clippy::cast_precision_loss, reason = "one digit is shown")]
pub fn bytes(count: u64) -> String {
    let mut value = count as f64;
    if count < 1024 {
        return format!("{count} bytes");
    }
    for unit in ["kilobytes", "megabytes"] {
        value /= 1024.0;
        if value < 1024.0 {
            return format!("{value:.1} {unit}");
        }
    }
    format!("{:.1} gigabytes", value / 1024.0)
}

/// 3 May 2026, where this PC is.
fn day(seconds: i64) -> String {
    let time = Timestamp::from_second(seconds).unwrap_or_default();
    let time = time.to_zoned_datetime(TimeZone::system());
    time.strftime("%-d %B %Y").to_string()
}

impl Files {
    /// Whether a file with a second name on disk is refused: that one may be outside what is open.
    pub fn single(&self, path: &Path) -> bool {
        path.starts_with(&self.boundary.home) || self.boundary.in_workspace(path)
    }

    /// How many characters one result about `shown` may hold.
    pub fn room(&self, shown: &str) -> i64 {
        (self.room - size(shown)).max(self.limits.least_room)
    }

    /// How long this call may go on from now. Nobody waits any more once `stop` is set.
    pub fn limit<'a>(&self, stop: &'a Stop) -> Limit<'a> {
        let until = Instant::now() + Duration::from_secs_f64(self.limits.search_s);
        Limit { until, stop }
    }

    pub fn entry(&self, path: &Path, source: &'static str, spelling: &str) -> Entry {
        Entry::new(path, source, self.boundary.workspace.as_deref(), spelling)
    }

    /// Reads a file's lines from one on, as many as fit. A line longer than a whole result comes in
    /// pieces. A picture is shown to the model, or gives nothing where that is up to the caller.
    pub fn read(&self, asked: &Read) -> Result<Option<Found>, Failed> {
        self.read_judged(&self.boundary.readable(&asked.path, false)?, asked)
    }

    fn read_judged(&self, path: &Path, asked: &Read) -> Result<Option<Found>, Failed> {
        let shown = self.boundary.show(path);
        let said = |what: &str, with: &[(&str, &str)]| {
            say("said", what, &[&[("path", &*shown)], with].concat())
        };
        let file = open_regular(path, self.single(path)).map_err(|refusal| {
            if matches!(refusal, Refusal::Swapped | Refusal::Unopened) {
                log::failed("read", refusal.name());
            }
            let failed = Failed::new(said(refusal.name(), &[]));
            match refusal.name() {
                "folder" => failed.note(said("folder_note", &[])),
                _ => failed,
            }
        })?;
        let broken = |error: io::Error| {
            log::error("read", error);
            Failed::new(said("unopened", &[]))
        };
        let info = file.metadata().map_err(broken)?;
        let most = self.limits.read_bytes;
        let mut data = Vec::new();
        let read = |most: u64, data: &mut Vec<u8>| (&file).take(most).read_to_end(data);
        read(most, &mut data).map_err(broken)?;
        // Every kind of picture has a zero byte early, and text that begins like one has none.
        if is_picture(path, &data) && has_zero(&data) {
            if !self.shows {
                return Ok(None);
            }
            let size = bytes(info.len());
            if info.len() > PICTURE_BYTES as u64 {
                let with = [("path", &*shown), ("size", &size)];
                return Err(Failed::new(say("picture", "too_large", &with)));
            }
            let rest = PICTURE_BYTES.saturating_sub(data.len()) as u64;
            read(rest, &mut data).map_err(broken)?;
            let when = day(info.mtime());
            return look(path, &shown, &data, &size, &when).map(Some);
        }
        let whole = data.len() as u64 >= info.len();
        let Some(content) = preview(&data, whole) else {
            return Err(Failed::new(said(
                "not_text",
                &[("size", &bytes(info.len()))],
            )));
        };
        let (span, body, more) = self.part(&lines(&content), asked, &shown)?;
        let name = path.file_name().map(text).unwrap_or_default();
        let head = say(
            "said",
            "head",
            &[
                ("name", &name),
                ("size", &bytes(info.len())),
                ("when", &day(info.mtime())),
                ("span", &span),
            ],
        );
        let note = if !more.is_empty() {
            said("more", &[("more", &more)])
        } else if data.len() as u64 >= most && info.len() > most {
            said("read_limit", &[("size", &bytes(most))])
        } else {
            String::new()
        };
        let prose = body.trim_end_matches('\n').to_owned();
        Ok(Some(Found {
            text: format!("{head}\n{prose}"),
            note,
            prose,
            report: sent(path),
            entries: vec![self.entry(path, "read_file", &name)],
            ..Found::default()
        }))
    }

    /// The part that is read in words, its text, and where the next one starts.
    fn part(
        &self,
        lines: &[&str],
        asked: &Read,
        shown: &str,
    ) -> Result<(String, String, String), Failed> {
        let (first, column, total) = (asked.from_line.max(1), asked.from_char.max(1), lines.len());
        let [first_said, column_said, total_said] = [first, column, total].map(|n| n.to_string());
        if total > 0 && first > total {
            let with = [("path", shown), ("total", &*total_said)];
            return Err(Failed::new(say("said", "few_lines", &with)));
        }
        let pending = lines.get(first - 1..).unwrap_or_default();
        let mut start = pending.first().copied().unwrap_or_default();
        let length = without_end(start).chars().count();
        let length_said = length.to_string();
        if column > 1 {
            if column > length {
                let with = [
                    ("path", shown),
                    ("line", &first_said),
                    ("total", &length_said),
                ];
                return Err(Failed::new(say("said", "few_characters", &with)));
            }
            let from = start.char_indices().nth(column - 1);
            start = from.map_or("", |(from, _)| &start[from..]);
        }
        let room = self.room(shown);
        if size(without_end(start)) > room {
            let piece = cut_inert(start, usize::try_from(room).unwrap_or_default());
            let end = column - 1 + piece.chars().count();
            let with = [
                ("line", &*first_said),
                ("total", &total_said),
                ("first", &column_said),
                ("last", &end.to_string()),
                ("length", &length_said),
            ];
            let more = format!("from_line={first}, from_char={}", end + 1);
            return Ok((say("said", "span_piece", &with), piece.to_owned(), more));
        }
        let (mut body, mut used, mut last) = (String::new(), 0, first - 1);
        for (index, line) in pending.iter().enumerate() {
            let line = if index == 0 { start } else { line };
            if !body.is_empty() && used + size(line) > room {
                break;
            }
            body.push_str(line);
            used += size(line);
            last += 1;
        }
        let which = match (total, column) {
            (0, _) => "span_empty",
            (_, 1) => "span",
            _ => "span_from",
        };
        let with = [
            ("first", &*first_said),
            ("column", &column_said),
            ("last", &last.to_string()),
            ("total", &total_said),
        ];
        let more = if last < total {
            format!("from_line={}", last + 1)
        } else {
            String::new()
        };
        Ok((say("said", which, &with), body, more))
    }

    /// Lists a folder: its folders first, then its files with size and date. When the time is up, what
    /// was looked at until then.
    pub fn list(&self, asked: &List, stop: &Stop) -> Result<Found, Failed> {
        let limit = self.limit(stop);
        let path = self.boundary.readable(&asked.path, true)?;
        if path.is_dir() {
            return self.list_judged(&path, asked, limit);
        }
        let which = if path.exists() {
            "not_folder"
        } else {
            "no_folder"
        };
        Err(self.not_listed(which, &path))
    }

    fn not_listed(&self, why: &str, path: &Path) -> Failed {
        let shown = self.boundary.show(path);
        Failed::new(say("listed", why, &[("path", &shown)]))
    }

    fn list_judged(&self, path: &Path, asked: &List, limit: Limit<'_>) -> Result<Found, Failed> {
        let shown = self.boundary.show(path);
        let no = |why| self.not_listed(why, path);
        let folder = open_folder(path).map_err(|error| {
            log::error("list", error);
            let changed = is_swapped(error) || error == Errno::NOENT;
            no(if changed { "swapped" } else { "unopened" })
        })?;
        let found = entries(&folder, self.limits.scanned);
        let (found, mut more) = found.map_err(|error| {
            log::error("list", error);
            no("unopened")
        })?;
        let asked_for = folded(&asked.pattern);
        let pattern = Pattern::new(&asked_for);
        let (mut rows, mut links) = (Vec::new(), Links::default());
        for (name, kind) in found {
            if limit.is_over() {
                more = true;
                break;
            }
            let said = text(&name);
            if (said.starts_with('.') && !asked.hidden)
                || (!asked_for.is_empty() && !pattern.matches(&folded(&said)))
            {
                continue;
            }
            let leads = leads_to_folder(&folder, &name, kind);
            let Some(led) = links.real(&path.join(&name)) else {
                more = true;
                continue;
            };
            if self.boundary.is_secret(&led) || self.boundary.is_hidden(&led, leads) {
                continue;
            }
            let (is_folder, line) = row(&folder, &name, &said, leads);
            rows.push((!is_folder, folded(&said), name, said, line));
        }
        rows.sort_by(|a, b| (a.0, &a.1).cmp(&(b.0, &b.1)));
        let total = rows.len();
        let count = total.to_string();
        let which = match (more, total) {
            (true, _) => "over",
            (_, 1) => "one",
            _ => "many",
        };
        let mut what = say("listed", which, &[("count", &count)]);
        if !asked_for.is_empty() {
            let with = [("what", &*what), ("pattern", &asked_for)];
            what = say("listed", "matching", &with);
        }
        let head = say("listed", "head", &[("path", &shown), ("what", &what)]);
        let rows = rows.into_iter().take(self.limits.entries);
        let rows = rows.map(|(_, _, name, said, line)| Row {
            text: line,
            entry: Some(self.entry(&path.join(name), "list_dir", &said)),
            prose: String::new(),
        });
        let room = (self.room(&shown) - size(&asked_for)).max(self.limits.least_room);
        let mut found = listing(head, rows.collect(), total, room, more);
        found.report = sent(path);
        Ok(found)
    }
}

/// A path as it is sent. One that is not text gives nothing: as text it could be another's.
pub fn sent(path: &Path) -> String {
    path.to_str().unwrap_or_default().to_owned()
}

/// A picture as the model sees it. What it shows was made by anyone, as a file's text was.
fn look(path: &Path, shown: &str, data: &[u8], size: &str, when: &str) -> Result<Found, Failed> {
    let called = say("picture", "name", &[]);
    let picture = prepare_up_to(data, PC_PIXELS).map_err(|wrong| {
        let why = wrong.words_of(&called, PC_PIXELS);
        Failed::new(say("picture", "unread", &[("path", shown), ("why", &why)]))
    })?;
    let [width, height] = [picture.width, picture.height].map(|side| side.to_string());
    let with = [
        ("name", &*path.file_name().map(text).unwrap_or_default()),
        ("size", size),
        ("width", &width),
        ("height", &height),
        ("when", when),
    ];
    let bytes = STANDARD.encode(&picture.bytes);
    Ok(Found {
        text: say("picture", "seen", &with),
        look: Some((called, format!("data:{};base64,{bytes}", picture.mime))),
        ..Found::default()
    })
}

/// Whether a file is meant as a picture, by its name or by how it begins.
fn is_picture(path: &Path, data: &[u8]) -> bool {
    let named = path.extension().map(|end| text(end).to_lowercase());
    named.is_some_and(|end| FILES.pictures.contains(&end))
        || PICTURES.iter().any(|start| data.starts_with(start))
        || (data.starts_with(b"RIFF") && data.get(8..12) == Some(b"WEBP"))
}

/// One line of a listing, and whether it is a folder's.
fn row(folder: &OwnedFd, name: &OsStr, said: &str, leads: bool) -> (bool, String) {
    let Ok(found) = itself(folder, name) else {
        return (false, format!("- {said} (unreadable)"));
    };
    let link = kind(&found) == FileType::Symlink;
    let end = if link { " (link)" } else { "" };
    if leads {
        return (true, format!("- {said}/{end}"));
    }
    if link {
        return (false, format!("- {said}{end}"));
    }
    let large = bytes(u64::try_from(found.st_size).unwrap_or_default());
    (false, format!("- {said}  {large}  {}", day(found.st_mtime)))
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::{
        fs::{self, Permissions},
        os::unix::fs::{PermissionsExt as _, symlink},
    };

    use rustix::time::{ClockId, clock_gettime};
    use serde_json::json;

    use super::*;
    use crate::home::{Home, asked};

    #[test]
    fn a_folder_swapped_for_a_link_after_the_check_is_not_read_or_listed() {
        let home = Home::new();
        let file = home.put("notes/a.md", "mine\n");
        let path = home
            .boundary
            .readable("~/Documents/notes/a.md", false)
            .unwrap();
        assert_eq!(path, file);
        let folder = home.boundary.readable("~/Documents/notes", true).unwrap();
        home.swap("notes");

        let read = home.read_judged(&path, &asked(json!({"path": ""})));
        assert!(
            read.unwrap_err()
                .text
                .contains("changed (a folder became a link)")
        );
        let stop = Stop::default();
        let listed = home.list_judged(&folder, &asked(json!({"path": ""})), home.limit(&stop));
        assert!(
            listed
                .unwrap_err()
                .text
                .contains("changed (a folder became a link)")
        );
    }

    /// Whoever may enter everything, as in some containers, finds nothing locked.
    #[test]
    fn a_folder_that_may_not_be_entered_is_not_said_to_have_changed() {
        let home = Home::new();
        home.put("locked/a.md", "mine\n");
        let locked = home.at("locked");
        fs::set_permissions(&locked, Permissions::from_mode(0o000)).unwrap();
        let read = home.read(&asked(json!({"path": "~/Documents/locked/a.md"})));
        let listed = home.list(
            &asked(json!({"path": "~/Documents/locked"})),
            &Stop::default(),
        );
        fs::set_permissions(&locked, Permissions::from_mode(0o700)).unwrap();
        if let (Err(read), Err(listed)) = (read, listed) {
            assert_eq!(read.text, "~/Documents/locked/a.md could not be opened.");
            assert_eq!(listed.text, "~/Documents/locked could not be listed.");
        }
    }

    #[test]
    fn a_folder_with_more_than_is_read_is_listed_from_that() {
        let mut home = Home::new();
        home.files.limits.scanned = 5;
        for name in 0..8 {
            home.put(&format!("many/{name}.md"), "");
        }
        let found = home
            .list(
                &asked(json!({"path": "~/Documents/many"})),
                &Stop::default(),
            )
            .unwrap();
        assert!(found.text.contains("(more than 5 items)"), "{}", found.text);
        assert!(found.truncated);
        assert_eq!(found.entries.len(), 5);
    }

    /// Followed anew for each name, these take many seconds.
    #[test]
    fn links_that_lead_to_one_another_are_listed_at_once() {
        let home = Home::new();
        let folder = home.at("chain");
        fs::create_dir(&folder).unwrap();
        for name in 0..3000 {
            symlink(format!("{}", name + 1), folder.join(name.to_string())).unwrap();
        }
        // Its own time at work, so that a busy PC does not count.
        let worked = || clock_gettime(ClockId::ThreadCPUTime).tv_sec;
        let began = worked();
        let found = home.list(
            &asked(json!({"path": "~/Documents/chain"})),
            &Stop::default(),
        );
        let found = found.unwrap();
        assert!(found.text.contains("(3000 items)"), "{}", found.text);
        assert!(worked() - began < 4);
    }

    #[test]
    fn a_listing_ends_when_the_time_is_up_or_nobody_waits() {
        let mut home = Home::new();
        home.put("notes/a.md", "");
        let args: List = asked(json!({"path": "~/Documents/notes"}));
        let stop = Stop::default();
        assert!(!home.list(&args, &stop).unwrap().truncated);
        stop.set();
        assert!(home.list(&args, &stop).unwrap().truncated);
        home.files.limits.search_s = 0.0;
        let found = home.list(&args, &Stop::default()).unwrap();
        assert!(found.text.contains("more than 0 items"), "{}", found.text);
    }

    /// Python opens the folder itself first, to look for a link on the way.
    #[test]
    fn a_file_in_a_folder_that_may_not_be_listed_is_not_read() {
        let home = Home::new();
        home.put("shut/a.md", "mine\n");
        home.put("shut/in/a.md", "mine\n");
        let shut = home.at("shut");
        fs::set_permissions(&shut, Permissions::from_mode(0o111)).unwrap();
        let free = fs::read_dir(&shut).is_ok(); // for whoever may read everything
        let read = |path: &str| home.read(&asked(json!({"path": format!("~/Documents/{path}")})));
        let read = ["shut/a.md", "shut/in/a.md"].map(|path| (path, read(path)));
        fs::set_permissions(&shut, Permissions::from_mode(0o700)).unwrap();
        for (path, read) in read {
            if !free {
                let text = read.unwrap_err().text;
                assert_eq!(text, format!("~/Documents/{path} could not be opened."));
            }
        }
    }

    #[test]
    fn a_path_that_is_not_text_is_not_sent_as_another() {
        assert_eq!(sent(Path::new("/a/b")), "/a/b");
        assert_eq!(sent(Path::new(OsStr::from_bytes(b"/a/\xff"))), "");
    }

    #[test]
    fn sizes_are_said_as_python_says_them() {
        for (count, said) in [
            (1023, "1023 bytes"),
            (1024, "1.0 kilobytes"),
            (1_048_575, "1024.0 kilobytes"),
            (5 << 20, "5.0 megabytes"),
            (3 << 40, "3072.0 gigabytes"),
        ] {
            assert_eq!(bytes(count), said);
        }
    }
}
