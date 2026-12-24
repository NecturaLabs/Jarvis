//! Watches a video for the model: what it says, some frames of it and its facts.
//!
//! FFprobe and FFmpeg, which read whatever the file holds, run in a sandbox with no network at all
//! that shows them the video read-only and lets them write to one private folder. One video is
//! watched at a time on this PC, whichever of Jarvis's programs asks.

use std::{
    fs::{File, OpenOptions, TryLockError},
    io,
    os::unix::fs::OpenOptionsExt as _,
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};

use jarvis_system::{
    file,
    folder::{self, Private},
    scope::{Job, Leash, Live, Ran, Stop, Trouble},
};
use jarvis_tools_web::{address, facts::seconds};
use serde::{Deserialize, Serialize};

use crate::{
    Caller, Failed, Media, Piece,
    download::{is_address, only_file},
    facts::{self, FACTS, say},
    log,
    sandbox::{self, Caps},
    video::{self, Facts, Probe, Sound, clock},
    ytdlp::{self, Fetch, Kind},
};

const PREFIX: &str = "watch-";
/// Where the sandbox sees a file of the user's.
const SOURCE: &str = "/in/video";
const FACTS_FILE: &str = "facts.json";
const CUTS_FILE: &str = "cuts.txt";
const SOUND_FILE: &str = "sound.raw";
const FFMPEG: &str = "/usr/bin/ffmpeg";
/// YouTube asks some players for proof that they are no bots. These need none and were served while
/// the usual ones were asked (2026-12-09).
const OTHER_PLAYERS: [&str; 2] = [
    "--extractor-args",
    "youtube:player_client=web_embedded,android_vr",
];

/// What to watch, once the caller has allowed it.
#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Source {
    Url(String),
    /// With `single`, a file with a second name on disk is refused.
    File {
        path: PathBuf,
        single: bool,
    },
}

#[derive(Deserialize)]
pub struct Watch {
    pub source: Source,
    pub start: Option<u32>,
    pub end: Option<u32>,
    pub frames: Option<u32>,
    /// Where the private folders are made.
    pub work: PathBuf,
    /// The file that whoever watches a video holds locked.
    pub lock: PathBuf,
    pub sockets: PathBuf,
}

/// What was found. All of it is the words of whoever made the video.
#[derive(Debug, PartialEq, Eq, Serialize)]
pub struct Seen {
    pub text: String,
    pub note: String,
}

/// What a call holds until nothing of it is left: its turn, and that it is not over.
type Hold = Arc<dyn Send + Sync>;
/// A private folder, with what lasts until it is gone.
type Place = Arc<(Private, Hold)>;

/// The video as the sandbox gets it: a file in the private folder, or one of the user's, open.
struct Video {
    place: Place,
    path: PathBuf,
    opened: Option<File>,
}

impl Video {
    fn folder(&self) -> &Path {
        self.place.0.path()
    }

    fn seen(&self) -> String {
        match self.opened {
            Some(_) => SOURCE.into(),
            None => self.path.display().to_string(),
        }
    }
}

impl From<Trouble> for Failed {
    fn from(trouble: Trouble) -> Self {
        match trouble {
            Trouble::Stopped { .. } => Self::Stopped(say("watch", "stopped", &[])),
            Trouble::NotStarted(kind) => Self::Inside(kind),
        }
    }
}

fn said(name: &str) -> Failed {
    Failed::Said(say("watch", name, &[]))
}

impl Media {
    /// Watches a video, for as long as that takes. The frames go to [`Caller::show`].
    pub async fn watch(
        &self,
        what: &Watch,
        caller: &dyn Caller,
        stop: Stop,
    ) -> Result<Seen, Failed> {
        let _leash = Leash(stop.clone());
        let opened = match &what.source {
            Source::Url(_) => None,
            Source::File { path, single } => Some(open(path, *single)?),
        };
        let turn = turn(what)?;
        let limits = &FACTS.limits;
        let left = seconds(limits.watched_download_s + 2.0 * limits.pass_s);
        folder::sweep(&what.work, PREFIX, left);
        let hold: Hold = Arc::new((turn, self.work().await));
        let (video, facts, site) = match &what.source {
            Source::Url(url) => {
                let (place, path, facts) = self.downloaded(url, &hold, what, &stop).await?;
                let opened = None;
                (
                    Video {
                        place,
                        path,
                        opened,
                    },
                    facts,
                    address::host(url),
                )
            }
            Source::File { path, .. } => {
                let path = path.clone();
                let place = place(what, &hold)?;
                (
                    Video {
                        place,
                        path,
                        opened,
                    },
                    Facts::default(),
                    String::new(),
                )
            }
        };
        let probe = self.probe(&video, &stop).await?;
        let part = video::window(probe.seconds, what.start, what.end)?;
        let count = what
            .frames
            .unwrap_or(limits.frames)
            .clamp(1, limits.most_frames);
        let moments = match probe.pictures {
            true => video::moments(part, count),
            false => Vec::new(),
        };
        let heard = async {
            let cuts = self.pass(&video, probe, part, &stop).await;
            // Nothing more is wanted from a video that cannot be read through.
            let cuts = cuts.inspect_err(|_| stop.set())?;
            let words = match probe.sound {
                true => transcript(&video.folder().join(SOUND_FILE), part.0, caller, &stop).await?,
                false => String::new(),
            };
            Ok::<_, Failed>((cuts, words))
        };
        let (heard, shown) = tokio::join!(heard, self.frames(&video, &moments, caller, &stop));
        let (cuts, words) = heard?;
        let line = video::line(&facts, probe, cuts, &site);
        let mut text = match site.is_empty() {
            true => {
                let line = line.strip_prefix("Video: ").unwrap_or(&line);
                format!("Video file {}: {line}", facts::name(&video.path))
            }
            false => line,
        };
        if part.0 > 0.0 || part.1 < probe.seconds {
            text += &format!(" Watched {} to {}.", clock(part.0), clock(part.1));
        }
        for more in [spoken(probe, &words), seen(probe, &shown)] {
            text.push('\n');
            text += &more;
        }
        Ok(Seen {
            text,
            note: say("watch", "note", &[]),
        })
    }

    /// Downloads the video at `url`. A site that took this for a bot is asked once more.
    async fn downloaded(
        &self,
        url: &str,
        hold: &Hold,
        what: &Watch,
        stop: &Stop,
    ) -> Result<(Place, PathBuf, Facts), Failed> {
        if !is_address(url) {
            return Err(Failed::Inside(io::ErrorKind::InvalidInput));
        }
        let limits = &FACTS.limits;
        let fields = "title,channel,uploader,upload_date,view_count,like_count,comment_count";
        let mut others = Vec::new();
        let mut tried = 1;
        let (ran, place) = loop {
            // Each try has a folder of its own: what the one before ran could write in the last.
            let place = place(what, hold)?;
            let folder = place.0.path();
            let facts = folder.join(FACTS_FILE);
            let mut extra = vec![
                "--print-to-file".into(),
                format!("after_move:%(.{{{fields}}})j"),
                facts.display().to_string(),
            ];
            extra.extend(others.iter().cloned());
            let fetch = Fetch {
                url,
                kind: Kind::Watched,
                into: folder,
                extra: &extra,
                bytes: limits.watched_bytes,
                limit: seconds(limits.watched_download_s),
                sockets: &what.sockets,
                holds: Box::new(place.clone()),
            };
            let ran = ytdlp::fetch(self, fetch, stop.clone()).await?;
            if ran.status == Some(0) || !ytdlp::is_bot_check(&ran) || tried == limits.tries {
                break (ran, place);
            }
            drop(place);
            tried += 1;
            others = OTHER_PLAYERS.map(String::from).to_vec();
            self.runner.sleep(seconds(limits.bot_check_wait_s)).await;
        };
        let refused = |why: &str| Failed::Said(say("watch", "no_video", &[("why", why)]));
        if ran.status != Some(0) {
            return Err(refused(&ytdlp::reason(Kind::Watched, &ran)));
        }
        let folder = place.0.path();
        let made = only_file(folder).ok_or_else(|| {
            log::lost("not-one-file");
            refused(&say("watch", "not_one", &[]))
        })?;
        let facts = file::read_written(&folder.join(FACTS_FILE), 65_536).unwrap_or_default();
        let facts = Facts::read(&String::from_utf8_lossy(&facts));
        Ok((place, made, facts))
    }

    /// Runs FFmpeg or FFprobe in its sandbox.
    async fn sandboxed(
        &self,
        what: &'static str,
        command: Vec<String>,
        video: &Video,
        limit: Duration,
        keep: usize,
        stop: &Stop,
    ) -> Result<Ran, Failed> {
        let unit = Self::unit(&format!("video-{what}"));
        let shows = video.opened.is_some();
        let input = video.opened.as_ref().map(File::try_clone).transpose()?;
        let job = Job {
            command: in_sandbox(
                Path::new("/"),
                &command,
                video.folder(),
                shows,
                &unit,
                limit,
            )
            .into_iter()
            .map(Into::into)
            .collect(),
            unit,
            limit,
            until: None,
            keep,
            input,
            given: Vec::new(),
            live: Live::default(),
            holds: Box::new(video.place.clone()),
        };
        let ran = self.runner.run(job, stop.clone()).await;
        log::ran(what, &ran, None);
        Ok(ran?)
    }

    async fn probe(&self, video: &Video, stop: &Stop) -> Result<Probe, Failed> {
        let limits = &FACTS.limits;
        let command = probe_command(&video.seen());
        let ran = self.sandboxed(
            "probe",
            command,
            video,
            seconds(limits.probe_s),
            limits.kept_probe,
            stop,
        );
        let ran = ran.await?;
        let found = (ran.status == Some(0)).then(|| video::probe(&ran.output));
        found.flatten().ok_or_else(|| said("unreadable"))
    }

    /// Writes the sound of a part to a file and counts the cuts between shots, if it has pictures.
    async fn pass(
        &self,
        video: &Video,
        probe: Probe,
        part: (f64, f64),
        stop: &Stop,
    ) -> Result<Option<usize>, Failed> {
        let limits = &FACTS.limits;
        let command = sound_command(&video.seen(), probe, part, video.folder());
        let ran = self.sandboxed(
            "sound",
            command,
            video,
            seconds(limits.pass_s),
            limits.kept_output,
            stop,
        );
        match ran.await?.status {
            Some(0) => {}
            Some(_) => return Err(said("not_through")),
            None => return Err(said("too_slow")),
        }
        let cuts = || {
            let written = file::read_written(&video.folder().join(CUTS_FILE), 16 << 20);
            let written = written.unwrap_or_default();
            written
                .windows(9)
                .filter(|some| some == b"pts_time:")
                .count()
        };
        Ok(probe.pictures.then(cuts))
    }

    /// Takes the frames and shows them. Gives the names of those the model sees; what FFmpeg could not
    /// take is left out.
    async fn frames(
        &self,
        video: &Video,
        moments: &[f64],
        caller: &dyn Caller,
        stop: &Stop,
    ) -> Vec<String> {
        if moments.is_empty() {
            return Vec::new();
        }
        let limits = &FACTS.limits;
        let command = frames_command(&video.seen(), moments, video.folder());
        let ran = self.sandboxed(
            "frames",
            command,
            video,
            seconds(limits.pass_s),
            limits.kept_output,
            stop,
        );
        if ran.await.is_err() {
            return Vec::new(); // stopped, or the pass beside this one says why
        }
        let mut shown = Vec::new();
        for (index, moment) in moments.iter().enumerate() {
            let (name, file) = (
                video::frame_name(*moment),
                video.folder().join(frame_file(index)),
            );
            if file.exists() && caller.show(&name, &file).await {
                shown.push(name);
            }
        }
        shown
    }
}

fn place(what: &Watch, hold: &Hold) -> Result<Place, Failed> {
    Ok(Arc::new((Private::new(&what.work, PREFIX)?, hold.clone())))
}

/// Opens a file of the user's once. The sandbox gets it open, so that it is the one that was checked.
fn open(path: &Path, single: bool) -> Result<File, Failed> {
    let opened = file::open_regular(path, single);
    let opened = opened.map_err(|why| Failed::Said(facts::unread(path, why)))?;
    let most = FACTS.limits.file_bytes;
    if opened.metadata()?.len() > most {
        let size = (most >> 30).to_string();
        let fill = [("name", &*facts::name(path)), ("size", &size)];
        return Err(Failed::Said(say("watch", "too_large", &fill)));
    }
    Ok(opened)
}

/// This PC's one turn to watch, which lasts until it is dropped.
#[derive(Debug)]
struct Turn(File);

impl Drop for Turn {
    /// Closing the file is not enough: a program that is just being started may have it open as well.
    fn drop(&mut self) {
        let _ = self.0.unlock();
    }
}

fn turn(what: &Watch) -> Result<Turn, Failed> {
    folder::make(&what.work)?;
    if let Some(folder) = what.lock.parent() {
        folder::make(folder)?;
    }
    let nofollow = i32::try_from(rustix::fs::OFlags::NOFOLLOW.bits()).unwrap_or_default();
    let held = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(0o600)
        .custom_flags(nofollow)
        .open(&what.lock)?;
    match held.try_lock() {
        Ok(()) => Ok(Turn(held)),
        Err(TryLockError::WouldBlock) => Err(said("busy")),
        Err(TryLockError::Error(error)) => Err(error.into()),
    }
}

/// What the sound says, each piece marked with where in the video it begins.
async fn transcript(
    sound: &Path,
    start: f64,
    caller: &dyn Caller,
    stop: &Stop,
) -> Result<String, Failed> {
    let limits = &FACTS.limits;
    let heard = Sound::open(sound);
    let unheard = say("watch", "unheard", &[]);
    let mut lines: Vec<String> = Vec::new();
    let mut first = 0;
    while first < heard.samples {
        if stop.is_set() {
            return Err(Failed::Stopped(say("watch", "stopped", &[])));
        }
        let end = heard.end_of_piece(first)?;
        if !heard.is_quiet(first, end)? {
            #[expect(clippy::cast_precision_loss, reason = "an hour of samples fits")]
            let at = |sample: usize| sample as f64 / limits.sound_hz as f64;
            let words = caller.hear(Piece {
                file: sound,
                first,
                end,
                limit: limits.hear_s.max(at(end - first) * limits.hear_per_s),
            });
            let words = match (words.await, lines.last_mut()) {
                (Some(words), _) => words,
                // Each may be waited for as long as a request, so two after another are the last.
                (None, Some(last)) if last.ends_with(&unheard) => {
                    last.truncate(last.len() - unheard.len());
                    last.push_str(&say("watch", "unheard_on", &[]));
                    break;
                }
                (None, _) => unheard.clone(),
            };
            let words = words.trim();
            if !words.is_empty() {
                lines.push(format!("[{}] {words}", clock(start + at(first))));
            }
        }
        first = end;
    }
    Ok(lines.join("\n").chars().take(limits.transcript).collect())
}

fn spoken(probe: Probe, words: &str) -> String {
    match (probe.sound, words) {
        (false, _) => say("watch", "no_sound", &[]),
        (true, "") => say("watch", "no_speech", &[]),
        (true, words) => say("watch", "speech", &[("words", words)]),
    }
}

fn seen(probe: Probe, shown: &[String]) -> String {
    match (probe.pictures, shown) {
        (false, _) => say("watch", "no_pictures", &[]),
        (true, []) => say("watch", "no_frames", &[]),
        (true, shown) => {
            let (count, names) = (shown.len().to_string(), shown.join(", "));
            say("watch", "frames", &[("count", &count), ("names", &names)])
        }
    }
}

/// The command that runs `command` with no network in `folder`, the only one it can write to. With
/// `shows`, a file of the user's is its standard input, and seen at `SOURCE`. `system` is the folder with this
/// computer's /usr.
pub fn in_sandbox(
    system: &Path,
    command: &[String],
    folder: &Path,
    shows: bool,
    unit: &str,
    limit: Duration,
) -> Vec<String> {
    let caps = Caps {
        what: "Jarvis video",
        tasks: FACTS.limits.watch_tasks,
        limit,
    };
    let folder = folder.display().to_string();
    let mut all = sandbox::start(unit, &caps);
    all.extend(["--setenv", "HOME", "/tmp"].map(String::from));
    all.extend(sandbox::system(system));
    all.extend(["--bind", &folder, &folder].map(String::from));
    if shows {
        all.extend(["--ro-bind-fd", "0", SOURCE].map(String::from));
    }
    all.extend(["--chdir", &folder, "--"].map(String::from));
    all.extend_from_slice(command);
    all
}

pub fn probe_command(source: &str) -> Vec<String> {
    let args = [
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
    ];
    let mut command = vec!["/usr/bin/ffprobe".to_owned()];
    command.extend(args.map(String::from));
    command.push(source.into());
    command
}

/// One pass over a part of the video, which reads it once: the sound as plain samples of 16 bits,
/// with no header to read, and a line for each frame that starts a new shot.
pub fn sound_command(
    source: &str,
    probe: Probe,
    (start, end): (f64, f64),
    folder: &Path,
) -> Vec<String> {
    let limits = &FACTS.limits;
    let mut command: Vec<String> = [
        FFMPEG,
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-filter_threads",
        "2",
    ]
    .map(String::from)
    .into();
    let (from, length) = (format!("{start:.3}"), format!("{:.3}", end - start));
    command.extend(["-threads", "4", "-ss", &from, "-t", &length, "-i", source].map(String::from));
    if probe.sound {
        let hz = limits.sound_hz.to_string();
        command.extend(
            [
                "-map", "0:a:0", "-vn", "-ac", "1", "-ar", &hz, "-f", "s16le",
            ]
            .map(String::from),
        );
        command.push(folder.join(SOUND_FILE).display().to_string());
    }
    if probe.pictures {
        let scene = limits.scene;
        let shots =
            format!("scale=320:-2,select='gt(scene,{scene})',metadata=print:file={CUTS_FILE}");
        command
            .extend(["-map", "0:v:0", "-an", "-vf", &shots, "-f", "null", "-"].map(String::from));
    }
    command
}

fn frame_file(index: usize) -> String {
    format!("frame-{index}.png")
}

/// One pass that writes a picture for each of `moments`.
pub fn frames_command(source: &str, moments: &[f64], folder: &Path) -> Vec<String> {
    let mut command: Vec<String> = [
        FFMPEG,
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-filter_threads",
        "1",
    ]
    .map(String::from)
    .into();
    for moment in moments {
        let at = format!("{moment:.3}");
        command.extend(["-threads", "1", "-ss", &at, "-i", source].map(String::from));
    }
    let side = FACTS.limits.frame_side;
    let size =
        format!("scale='min({side},iw)':'min({side},ih)':force_original_aspect_ratio=decrease");
    for index in 0..moments.len() {
        let stream = format!("{index}:v:0");
        command.extend(
            [
                "-map",
                &stream,
                "-frames:v",
                "1",
                "-vf",
                &size,
                "-threads",
                "1",
            ]
            .map(String::from),
        );
        command.push(folder.join(frame_file(index)).display().to_string());
    }
    command
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use super::*;

    #[test]
    fn a_folder_or_a_file_that_is_too_large_is_not_watched() {
        let folder = Private::new(&std::env::temp_dir(), "media-").unwrap();
        let no = open(folder.path(), true).unwrap_err();
        let name = facts::name(folder.path());
        assert_eq!(no, Failed::Said(format!("{name} is a folder.")));
        let path = folder.path().join("long.mkv");
        let file = File::create(&path).unwrap();
        let most = FACTS.limits.file_bytes; // with nothing written, it takes no room
        file.set_len(most).unwrap();
        assert!(open(&path, true).is_ok());
        file.set_len(most + 1).unwrap();
        let why = "long.mkv is too large to watch (over 8 GB).".to_owned();
        assert_eq!(open(&path, true).unwrap_err(), Failed::Said(why));
    }

    #[test]
    fn one_video_is_watched_at_a_time() {
        let folder = Private::new(&std::env::temp_dir(), "media-").unwrap();
        let what = Watch {
            source: Source::Url(String::new()),
            start: None,
            end: None,
            frames: None,
            work: folder.path().join("work"),
            lock: folder.path().join("lock/.watching"),
            sockets: folder.path().into(),
        };
        let held = turn(&what).unwrap();
        assert_eq!(turn(&what).unwrap_err(), said("busy"));
        // As a program has it open that is just being started.
        let shared = held.0.try_clone().unwrap();
        drop(held);
        assert!(turn(&what).is_ok());
        drop(shared);
    }
}
