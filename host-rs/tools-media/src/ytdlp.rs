//! Runs yt-dlp on one address, where it can reach nothing but public addresses and write nothing but
//! one folder.
//!
//! The job has a scope of its own, which caps its memory, tasks and time, and in it a sandbox without
//! a network, with an empty home. In there this program's own `bridge` listens on the sandbox's
//! loopback and carries each connection to the Unix socket of the job's `Proxy`, so yt-dlp, FFmpeg
//! and Node reach the web only through it. The address goes in a file, as every command line can be
//! read by others.

use std::{
    any::Any,
    fs::{File, OpenOptions},
    io::{self, Write as _},
    os::unix::fs::OpenOptionsExt as _,
    path::Path,
    sync::Arc,
    time::Duration,
};

use jarvis_system::{
    folder::{self, Private},
    scope::{Job, Live, Ran, Stop, Trouble},
};
use jarvis_tools_web::{facts::seconds, proxy::Proxy};
use serde_json::json;

use crate::{
    Media,
    bridge::JOB_FILE,
    facts::{FACTS, say},
    log,
    sandbox::{self, Caps},
};

pub const DONE_FILE: &str = "done.txt";
const URL_FILE: &str = "url.txt";
const SOCKET_FILE: &str = "proxy.sock";
/// How the folders for these begin.
const SOCKETS: &str = "download-";
/// Longer than this after a job's time is up, its private folder belongs to nobody.
pub const LEFT: Duration = Duration::from_secs(600);
/// The proxy's port on the sandbox's own loopback, and where the sandbox sees its socket and this
/// program.
const PORT: u16 = 3128;
const SOCKET_FOLDER: &str = "/run/bridge";
const PROGRAM: &str = "/run/jarvis-tools";
const HOME: &str = "/tmp/home";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Video,
    Audio,
    /// A video at the size the model sees.
    Watched,
}

impl Kind {
    fn format(self) -> &'static [&'static str] {
        match self {
            Self::Video => &[
                "-f",
                "bv*[height<=1080]+ba/b[height<=1080]/b",
                "--merge-output-format",
                "mp4",
                "-S",
                "res:1080,vcodec:h264,acodec:aac", // what every player and site takes
            ],
            Self::Audio => &["-f", "ba[ext=m4a]/ba/b"],
            Self::Watched => &[
                "-f",
                "bv*[height<=720]+ba/b[height<=720]/b",
                "--merge-output-format",
                "mp4",
                "-S",
                "res:720",
            ],
        }
    }

    /// Seconds of the longest recording that yt-dlp takes.
    fn longest(self) -> u32 {
        match self {
            Self::Watched => FACTS.limits.watched_s,
            Self::Video | Self::Audio => FACTS.limits.longest_s,
        }
    }
}

/// The yt-dlp command for the address in `folder`'s `url.txt`.
pub fn command(kind: Kind, folder: &Path, extra: &[String]) -> Vec<String> {
    let inside = |name: &str| folder.join(name).display().to_string();
    let mut command: Vec<String> = [
        "/usr/bin/yt-dlp",
        "--ignore-config", // nothing the user's own settings for it hold
        "--no-plugin-dirs",
        "--no-cache-dir",
        "--no-playlist",
        "--quiet",
        "--no-progress",
        "--no-colors",
        "--downloader",
        "native",
        "--js-runtimes",
        "node", // YouTube's pages need one
        "--match-filter",
    ]
    .map(String::from)
    .into();
    command.push(format!(
        "!is_live & !playlist_id & duration <= {}",
        kind.longest()
    ));
    command.extend(["--windows-filenames", "--no-mtime", "--paths"].map(String::from));
    command.push(folder.display().to_string());
    command.extend(["--output", "%(title).80B [%(id)s].%(ext)s"].map(String::from));
    command.extend(["--print-to-file", "after_move:filepath"].map(String::from));
    command.push(inside(DONE_FILE));
    command.extend(kind.format().iter().map(|part| String::from(*part)));
    command.extend_from_slice(extra);
    command.push("--batch-file".into());
    command.push(inside(URL_FILE));
    command
}

/// All that yt-dlp and its helpers find in their environment: the proxy, and no sound.
fn environment(proxy: &str) -> serde_json::Value {
    json!({
        "PATH": "/usr/bin",
        "HOME": HOME,
        "LANG": "C.UTF-8",
        "HTTP_PROXY": proxy,
        "HTTPS_PROXY": proxy,
        "ALL_PROXY": proxy,
        "http_proxy": proxy, // FFmpeg reads only these
        "https_proxy": proxy,
        "all_proxy": proxy,
        "NO_PROXY": "",
        "no_proxy": "",
        "PIPEWIRE_REMOTE": "/nonexistent",
        "PULSE_SERVER": "unix:/nonexistent",
    })
}

/// One address to download, and where to.
pub struct Fetch<'a> {
    pub url: &'a str,
    pub kind: Kind,
    /// A new folder, the only one that can be written to. Nothing from an earlier try may be in it.
    pub into: &'a Path,
    pub extra: &'a [String],
    pub bytes: i64,
    pub limit: Duration,
    /// Where the folder for the proxy's socket is made. Its path must be short.
    pub sockets: &'a Path,
    /// Kept until nothing of the job is left.
    pub holds: Box<dyn Any + Send>,
}

/// Runs the job to its end.
pub async fn fetch(media: &Media, what: Fetch<'_>, stop: Stop) -> Result<Ran, Trouble> {
    let kind = what.kind;
    let ran = job(media, what, stop).await;
    let why = ran.as_ref().ok().filter(|ran| ran.status != Some(0));
    log::ran("download", &ran, why.map(|ran| why_not(kind, ran)));
    ran
}

async fn job(media: &Media, what: Fetch<'_>, stop: Stop) -> Result<Ran, Trouble> {
    let failed = |error: io::Error| Trouble::NotStarted(error.kind());
    folder::make(what.sockets).map_err(failed)?;
    let over = seconds(FACTS.limits.download_s) + LEFT; // the longest of all that share the place
    folder::sweep(what.sockets, SOCKETS, over);
    let bridged = Private::new(what.sockets, SOCKETS).map_err(failed)?;
    let socket = bridged.path().join(SOCKET_FILE);
    let proxy = Proxy::start(&socket, media.wire.clone(), &*media.networks, what.bytes);
    let proxy = proxy.map_err(failed)?;
    write_new(&what.into.join(URL_FILE), &format!("{}\n", what.url)).map_err(failed)?;
    let job = json!({
        "argv": command(what.kind, what.into, what.extra),
        "env": environment(&proxy.url(PORT)),
    });
    let file = what.into.join(JOB_FILE);
    write_new(&file, &job.to_string()).map_err(failed)?;
    let unit = Media::unit("download");
    let sandbox = in_sandbox(Path::new("/"), what.into, bridged.path(), &unit, what.limit);
    let ran = media.runner.run(
        Job {
            command: sandbox.into_iter().map(Into::into).collect(),
            unit,
            limit: what.limit,
            until: None,
            keep: FACTS.limits.kept_output,
            input: Some(File::open(&*media.program).map_err(failed)?),
            given: Vec::new(),
            live: Live::default(),
            holds: Box::new((proxy, Arc::new(bridged), what.holds)),
        },
        stop,
    );
    let ran = ran.await;
    let _ = std::fs::remove_file(&file); // it holds a credential, which is no good any more
    ran
}

/// Writes a file for the sandbox, whose programs may have written there before. What stands at its
/// name is not written through or over: a link would lead out of the folder.
fn write_new(file: &Path, text: &str) -> io::Result<()> {
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(file)?;
    file.write_all(text.as_bytes())
}

/// The command that runs the bridge, and with it the job, in `folder`. `system` is the folder with this
/// computer's /usr, and `sockets` holds the socket of the proxy. This program itself is the standard
/// input, and shown in the sandbox from there.
pub fn in_sandbox(
    system: &Path,
    folder: &Path,
    sockets: &Path,
    unit: &str,
    limit: Duration,
) -> Vec<String> {
    let caps = Caps {
        what: "Jarvis download",
        tasks: FACTS.limits.download_tasks,
        limit,
    };
    let folder = folder.display().to_string();
    let mut command = sandbox::start(unit, &caps);
    command.extend(sandbox::system(system));
    command.extend(sandbox::places(system, &["/sbin"]));
    command.extend(
        [
            "--ro-bind",
            "/etc",
            "/etc", // the certificate authorities
            "--tmpfs",
            "/run", //
            "--dir",
            HOME, //
            "--bind",
            &folder,
            &folder, //
            "--bind",
            &sockets.display().to_string(),
            SOCKET_FOLDER, //
            // A copy: a program that was built anew while it runs has no file left to mount.
            "--perms",
            "0755",
            "--ro-bind-data",
            "0",
            PROGRAM, //
            "--",
            PROGRAM,
            "bridge",
            &folder,
            &PORT.to_string(),
        ]
        .map(String::from),
    );
    command.push(format!("{SOCKET_FOLDER}/{SOCKET_FILE}"));
    command
}

/// Why yt-dlp failed, in a few plain words.
pub fn reason(kind: Kind, ran: &Ran) -> String {
    say("why", why_not(kind, ran), &[])
}

fn why_not(kind: Kind, ran: &Ran) -> &'static str {
    let said = ran.output.to_lowercase();
    let has = |words: &[&str]| words.iter().any(|some| said.contains(some));
    if ran.status.is_none() {
        "too_slow"
    } else if has(&["does not pass filter", "live"]) {
        match kind {
            Kind::Watched => "filter_watched",
            Kind::Video | Kind::Audio => "filter",
        }
    } else if has(&["unsupported url"]) {
        "site"
    } else if is_bot_check(ran) {
        "bot"
    } else if has(&["private", "sign in", "members"]) {
        "account"
    } else {
        "other"
    }
}

pub fn is_bot_check(ran: &Ran) -> bool {
    ran.output.to_lowercase().contains(&FACTS.bot_check)
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::{fs, os::unix::fs::symlink};

    use super::*;

    #[test]
    fn a_link_left_in_the_folder_is_not_written_through() {
        let place = Private::new(&std::env::temp_dir(), "media-").unwrap();
        let mine = place.path().join("mine");
        fs::write(&mine, "mine").unwrap();
        for name in [URL_FILE, JOB_FILE] {
            let file = place.path().join(name);
            symlink(&mine, &file).unwrap();
            assert!(write_new(&file, "theirs").is_err());
        }
        assert_eq!(fs::read_to_string(mine).unwrap(), "mine");
    }
}
