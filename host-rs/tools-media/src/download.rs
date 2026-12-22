//! Downloads one video, or its sound, into a folder of the user's.
//!
//! One runs at a time. The file is made in a private folder beside the others and moved out of it
//! under a name that takes no other file's place.

use std::{
    fs, io,
    os::unix::fs::PermissionsExt as _,
    path::{Path, PathBuf},
    sync::Arc,
};

use jarvis_system::{
    file,
    folder::{self, Private},
    scope::{Ran, Stop, Trouble},
};
use jarvis_tools_web::{address, facts::seconds};
use serde::Deserialize;

use crate::{
    Caller, Failed, Leash, Media,
    facts::{FACTS, say},
    log,
    ytdlp::{self, DONE_FILE, Fetch, Kind, LEFT},
};

const PREFIX: &str = ".jarvis-download-";

/// One download, as it was asked for.
#[derive(Deserialize)]
pub struct Download {
    pub url: String,
    pub audio: bool,
    pub folder: PathBuf,
    /// The user's own folder, which is left out when a path is shown.
    pub home: PathBuf,
    /// Where the socket of the job's proxy goes.
    pub sockets: PathBuf,
}

impl Media {
    /// Downloads and says in one line how that ended. [`Caller::started`] hears when it begins.
    pub async fn download(
        &self,
        what: &Download,
        caller: &dyn Caller,
        stop: Stop,
    ) -> Result<String, Failed> {
        if !is_address(&what.url) {
            return Err(Failed::Inside(io::ErrorKind::InvalidInput));
        }
        let turn = self.downloading.clone().try_acquire_owned();
        let turn = turn.map_err(|_| Failed::Said(say("download", "busy", &[])))?;
        fs::create_dir_all(&what.folder).map_err(|error| {
            let why = os_words(&error, &what.folder);
            Failed::Said(say("download", "not_started", &[("why", &why)]))
        })?;
        let site = match address::host(&what.url) {
            none if none.is_empty() => say("download", "some_site", &[]),
            site => site,
        };
        let fill = [
            ("kind", if what.audio { "audio" } else { "video" }),
            ("site", &site),
            ("folder", &what.shown()),
        ];
        let text = say("download", "started", &fill);
        caller.started(&text, &say("download", "started_note", &[]));
        let _leash = Leash(stop.clone());
        let work = (turn, self.work().await);
        match self.fetched(what, work, stop).await {
            Err(Trouble::Stopped { .. }) => Err(Failed::Stopped(say("download", "failed", &[]))),
            Err(Trouble::NotStarted(_)) => Ok(say("download", "failed", &[])),
            Ok(line) => Ok(line),
        }
    }

    async fn fetched(
        &self,
        what: &Download,
        work: impl Send + Sync + 'static,
        stop: Stop,
    ) -> Result<String, Trouble> {
        let failed = |error: io::Error| Trouble::NotStarted(error.kind());
        let limit = seconds(FACTS.limits.download_s);
        folder::sweep(&what.folder, PREFIX, limit + LEFT);
        // The turn goes after the folder.
        let place = Arc::new((Private::new(&what.folder, PREFIX).map_err(failed)?, work));
        let into = place.0.path();
        let kind = if what.audio { Kind::Audio } else { Kind::Video };
        let fetch = Fetch {
            url: &what.url,
            kind,
            into,
            extra: &[],
            bytes: FACTS.limits.download_bytes,
            limit,
            sockets: &what.sockets,
            holds: Box::new(place.clone()),
        };
        let ran = ytdlp::fetch(self, fetch, stop).await?;
        what.finished(kind, &ran, into).map_err(|error| {
            log::lost(log::kind_code(error.kind()));
            failed(error)
        })
    }
}

impl Download {
    fn finished(&self, kind: Kind, ran: &Ran, folder: &Path) -> io::Result<String> {
        let thing = if self.audio { "sound" } else { "video" };
        let refused = |why: String| {
            let fill = [("what", thing), ("why", &why)];
            Ok(say("download", "refused", &fill))
        };
        if ran.status != Some(0) {
            return refused(ytdlp::reason(kind, ran));
        }
        let Some(made) = only_file(folder) else {
            log::lost("not-one-file");
            return refused(say("download", "not_one", &[("what", thing)]));
        };
        let at = move_in(&made, &self.folder)?;
        let name = at.file_stem().unwrap_or_default().to_string_lossy();
        let fill = [("what", thing), ("name", &*name), ("folder", &self.shown())];
        Ok(say("download", "done", &fill))
    }

    fn shown(&self) -> String {
        match self.folder.strip_prefix(&self.home) {
            Ok(inside) if inside.as_os_str().is_empty() => ".".into(),
            Ok(inside) => inside.display().to_string(),
            Err(_) => self.folder.display().to_string(),
        }
    }
}

/// Whether this is one web address. It goes on a line of a file that may name several.
pub fn is_address(url: &str) -> bool {
    let web = ["http://", "https://"].iter().any(|scheme| {
        url.get(..scheme.len())
            .is_some_and(|start| start.eq_ignore_ascii_case(scheme))
    });
    web && !url.contains(|c: char| c.is_whitespace() || c.is_control())
}

/// The one file that yt-dlp says it made in `folder`, once it can be read by other programs.
pub fn only_file(folder: &Path) -> Option<PathBuf> {
    let listed = file::read_written(&folder.join(DONE_FILE), 65_536)?;
    let listed = String::from_utf8_lossy(&listed);
    let mut made = listed.lines().filter(|line| !line.trim().is_empty());
    let (one, None) = (PathBuf::from(made.next()?), made.next()) else {
        return None;
    };
    if one.parent() != Some(folder) {
        return None;
    }
    let open = file::written(&one)?;
    open.set_permissions(fs::Permissions::from_mode(0o644))
        .ok()?;
    Some(one)
}

/// Moves a file into `folder` under its name, or `name (2)`, `(3)` and so on when one is taken. The
/// new name is a second one at first, as that never replaces a file that took it meanwhile.
fn move_in(made: &Path, folder: &Path) -> io::Result<PathBuf> {
    let part =
        |part: Option<&std::ffi::OsStr>| part.unwrap_or_default().to_string_lossy().into_owned();
    let (stem, name) = (part(made.file_stem()), part(made.file_name()));
    let ending = &name[stem.len().min(name.len())..];
    let mut number = 1;
    loop {
        let to = match number {
            1 => folder.join(made.file_name().unwrap_or_default()),
            _ => folder.join(format!("{stem} ({number}){ending}")),
        };
        match fs::hard_link(made, &to) {
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => number += 1,
            linked => {
                linked?;
                fs::remove_file(made)?;
                return Ok(to);
            }
        }
    }
}

/// An error of the system's in the words that Python has for it.
fn os_words(error: &io::Error, path: &Path) -> String {
    let words = error.to_string();
    let words = words.split(" (os error").next().unwrap_or_default();
    let number = error.raw_os_error().unwrap_or_default();
    format!("[Errno {number}] {words}: '{}'", path.display())
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use super::*;

    #[test]
    fn a_file_never_takes_the_place_of_another() {
        let folder = Private::new(&std::env::temp_dir(), "media-").unwrap();
        let (from, to) = (folder.path().join("from"), folder.path().join("to"));
        for folder in [&from, &to] {
            fs::create_dir(folder).unwrap();
        }
        for name in ["Clip [a].mp4", "Clip [a] (2).mp4"] {
            fs::write(to.join(name), "theirs").unwrap();
        }
        let made = from.join("Clip [a].mp4");
        fs::write(&made, "new").unwrap();
        let at = move_in(&made, &to).unwrap();
        assert_eq!(at, to.join("Clip [a] (3).mp4"));
        assert_eq!(fs::read(at).unwrap(), b"new");
        assert_eq!(fs::read(to.join("Clip [a].mp4")).unwrap(), b"theirs");
        assert!(!made.exists());
    }

    #[test]
    fn only_a_plain_file_in_the_folder_is_taken() {
        let folder = Private::new(&std::env::temp_dir(), "media-").unwrap();
        let at = |name: &str| folder.path().join(name);
        let says = |lines: String| fs::write(at(DONE_FILE), lines).unwrap();
        fs::write(at("a.mp4"), "a").unwrap();
        std::os::unix::fs::symlink("/etc/hostname", at("link.mp4")).unwrap();
        says(format!("{}\n", at("a.mp4").display()));
        assert_eq!(only_file(folder.path()), Some(at("a.mp4")));
        for bad in [
            String::new(),
            format!("{0}\n{0}\n", at("a.mp4").display()),
            format!("{}\n", at("link.mp4").display()),
            format!("{}\n", at("missing.mp4").display()),
            "/etc/hostname\n".into(),
        ] {
            says(bad);
            assert_eq!(only_file(folder.path()), None);
        }
    }
}
