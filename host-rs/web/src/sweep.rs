//! What is tidied up while the server runs: pictures that nobody sent, and below the accounts' folders
//! recordings that nobody sent, old logs, and chats that were quiet for long, which are compressed.
//!
//! A worker can write in these folders, so nothing in them is reached through a link.

use std::{
    fs, io,
    path::{Path, PathBuf},
    thread,
    time::{Duration, SystemTime},
};

use jarvis_logs::LogFiles;
use jarvis_program::log::{Event, Level};
use jarvis_records::{TRANSCRIPT, is_session, transcript::Transcript};
use jarvis_system::inside::Inside;

use crate::{runs::pictures, speech::kept};

const DAY: Duration = Duration::from_secs(86_400);
/// How long nobody wrote or spoke in a chat that is compressed.
const QUIET: Duration = DAY.saturating_mul(7);
/// The start stays quick.
const FIRST: Duration = Duration::from_secs(300);
const EVERY: Duration = Duration::from_secs(6 * 3600);

/// Tidies up below `profiles` for as long as the program runs.
pub fn begin(profiles: PathBuf, logs: LogFiles) -> io::Result<()> {
    let work = move || {
        forget_waiting(&profiles); // what waited while nobody served
        thread::sleep(FIRST);
        loop {
            forget_waiting(&profiles);
            sweep(&profiles, &logs, SystemTime::now());
            thread::sleep(EVERY);
        }
    };
    let sweeper = thread::Builder::new().name("jarvis-sweep".into());
    sweeper.spawn(work).map(drop)
}

/// Deletes the pictures that nobody sent, which wait beside the folders of the accounts.
fn forget_waiting(profiles: &Path) {
    if let Some(state) = profiles.parent() {
        pictures::sweep(state);
    }
}

/// What cannot be tidied up is left for the next time.
fn sweep(profiles: &Path, logs: &LogFiles, now: SystemTime) {
    let accounts = fs::read_dir(profiles).into_iter().flatten().flatten();
    let accounts = accounts.filter(|one| one.file_type().is_ok_and(|kind| kind.is_dir()));
    let (mut frozen, mut failed) = (0, 0);
    for account in accounts {
        let profile = account.path();
        let _ = kept::forget_unsent(&profile);
        if let Ok(old) = Inside::open(&profile, "state/jarvis/logs") {
            // Its workers wrote them before ADR 0074. Nothing else deletes them.
            logs.prune(old.into_handle());
        }
        for session in sessions(&profile) {
            match freeze(&profile, &session, now.checked_sub(QUIET).unwrap_or(now)) {
                Ok(is_frozen) => frozen += u64::from(is_frozen),
                Err(_) => failed += 1,
            }
        }
    }
    if frozen + failed > 0 {
        let level = if failed == 0 {
            Level::Info
        } else {
            Level::Warning
        };
        Event::new(
            level,
            "web.chats.compressed",
            "Quiet web chats were compressed",
        )
        .count("chats", frozen)
        .count("failed", failed)
        .write();
    }
}

fn sessions(profile: &Path) -> Vec<String> {
    let Ok(folder) = Inside::open(profile, jarvis_records::TRANSCRIPTS) else {
        return Vec::new(); // nothing was said there yet
    };
    let names = folder.names().into_iter().flatten().flatten();
    let ending = format!(".{TRANSCRIPT}");
    let session = |name: Vec<u8>| {
        let name = String::from_utf8(name).ok()?;
        let session = name.strip_suffix(&ending)?;
        is_session(session).then(|| session.to_owned())
    };
    names.filter_map(session).collect()
}

fn freeze(profile: &Path, session: &str, quiet: SystemTime) -> anyhow::Result<bool> {
    if kept::changed(profile, session)?.is_some_and(|at| at > quiet) {
        return Ok(false); // somebody listened or spoke since
    }
    if !Transcript::of(profile, session)?.freeze(quiet)? {
        return Ok(false);
    }
    match kept::freeze(profile, session) {
        Err(error) if error.kind() != io::ErrorKind::NotFound => Err(error.into()),
        _ => Ok(true),
    }
}

#[cfg(test)]
mod tests {
    use std::{
        fs::File,
        os::unix::fs::symlink,
        path::Path,
        process::{Command, Stdio},
        time::Instant,
    };

    use jarvis_records::COLD;
    use tempfile::TempDir;

    use super::*;

    const SESSION: &str = "20261201-120000-abcdef";
    const CLIP: &str = "reply-0123456789abcdef";

    struct Site {
        home: TempDir,
        logs: LogFiles,
        now: SystemTime,
    }

    impl Site {
        fn new() -> Self {
            let home = TempDir::new().unwrap();
            let logs = LogFiles::open(&home.path().join("log"), "web", None);
            let now = SystemTime::now();
            Self { home, logs, now }
        }

        fn state(&self, account: &str) -> PathBuf {
            let profiles = self.home.path().join("profiles");
            profiles.join(account).join("state/jarvis")
        }

        fn transcript(&self, account: &str, ending: &str) -> PathBuf {
            let folder = self.state(account).join("transcripts");
            folder.join(format!("{SESSION}.{ending}"))
        }

        fn sweep(&self) {
            sweep(&self.home.path().join("profiles"), &self.logs, self.now);
        }

        /// A file that was changed `ago` before now.
        fn file(&self, at: &Path, data: &[u8], ago: Duration) {
            fs::create_dir_all(at.parent().unwrap()).unwrap();
            fs::write(at, data).unwrap();
            let file = File::options().append(true).open(at).unwrap();
            file.set_modified(self.now.checked_sub(ago).unwrap())
                .unwrap();
        }

        /// A chat with one recording.
        fn chat(&self, account: &str, ago: Duration, spoken: Duration) -> PathBuf {
            let line = b"{\"content\":\"herons\"}\n";
            self.file(&self.transcript(account, TRANSCRIPT), line, ago);
            let clip = self
                .state(account)
                .join(format!("speech/{SESSION}/{CLIP}.wav"));
            self.file(&clip, &wav(), spoken);
            clip
        }
    }

    /// A second of silence.
    fn wav() -> Vec<u8> {
        let (size, rate) = (48_000_u32, 24_000_u32);
        let numbers = [16, 0x1_0001, rate, rate * 2, 0x10_0002].map(u32::to_le_bytes);
        let mut wav = [&b"RIFF"[..], &(size + 36).to_le_bytes(), b"WAVEfmt "].concat();
        wav.extend(numbers.concat());
        wav.extend([&b"data"[..], &size.to_le_bytes()].concat());
        wav.resize(wav.len() + size as usize, 0);
        wav
    }

    fn names(folder: &Path) -> Vec<String> {
        let files = fs::read_dir(folder).unwrap();
        let mut names: Vec<_> = files
            .map(|file| file.unwrap().file_name().into_string().unwrap())
            .collect();
        names.sort();
        names
    }

    #[test]
    fn a_chat_is_compressed_once_nobody_wrote_or_spoke_in_it_for_long() {
        let site = Site::new();
        let is_old = QUIET + DAY;
        let old = site.chat("old", is_old, is_old);
        site.chat("written", DAY, is_old);
        let heard = site.chat("heard", is_old, DAY);
        let broken = site.chat("broken", is_old, is_old);
        site.file(&broken, b"no sound", is_old);
        site.sweep();
        for (account, is_cold) in [
            ("old", true),
            ("written", false),
            ("heard", false),
            ("broken", true),
        ] {
            let there = [TRANSCRIPT, COLD].map(|it| site.transcript(account, it).exists());
            assert_eq!(there, [!is_cold, is_cold], "{account}");
        }
        assert!(heard.exists());
        assert_eq!(fs::read(&broken).unwrap(), b"no sound");
        assert_eq!(names(broken.parent().unwrap()).len(), 1);
        // Without the program that does it, a recording stays as it is.
        let ffmpeg = Command::new("ffmpeg")
            .arg("-version")
            .stdout(Stdio::null())
            .status();
        let kept = if ffmpeg.is_ok() {
            format!("{CLIP}.24000.opus")
        } else {
            format!("{CLIP}.wav")
        };
        assert_eq!(names(old.parent().unwrap()), [kept]);
        let (said, played) = (
            wav(),
            kept::reply(&profile(&site), SESSION, &format!("{CLIP}.wav")).unwrap(),
        );
        assert_eq!(played[..4], *b"RIFF");
        assert_eq!(played[20..28], said[20..28]); // the same kind of sound, at the same rate
        assert!(played.len().abs_diff(said.len()) < said.len() / 10);
    }

    #[test]
    fn a_picture_that_nobody_sent_goes_when_the_program_starts() {
        let site = Site::new();
        let uploads = site.home.path().join("uploads/one");
        let (old, new) = (
            uploads.join("a".repeat(32) + ".png"),
            uploads.join("b".repeat(32) + ".jpg"),
        );
        site.file(&old, b"picture", QUIET);
        site.file(&new, b"picture", Duration::ZERO);
        begin(site.home.path().join("profiles"), site.logs.clone()).unwrap();
        let until = Instant::now() + Duration::from_secs(20);
        while old.exists() && Instant::now() < until {
            thread::sleep(Duration::from_millis(5));
        }
        assert!(!old.exists());
        assert!(new.exists());
    }

    fn profile(site: &Site) -> PathBuf {
        site.home.path().join("profiles/old")
    }

    #[test]
    fn what_nobody_sent_and_old_logs_go_and_nothing_behind_a_link() {
        let site = Site::new();
        let away = site.home.path().join("away");
        let long = Duration::from_secs(400 * 86_400);
        let (clip, day) = ("a".repeat(32) + ".wav", "2020-01-01/web.jsonl");
        for folder in ["speech/pending", "logs"] {
            site.file(&away.join(folder).join(&clip), b"sound", long);
            site.file(&away.join(folder).join(day), b"{}\n", long);
            let link = site.state("linked").join(folder);
            fs::create_dir_all(link.parent().unwrap()).unwrap();
            symlink(away.join(folder), link).unwrap();
        }
        let transcript = away.join(format!("transcripts/{SESSION}.{TRANSCRIPT}"));
        site.file(&transcript, b"{}\n", long);
        symlink(
            away.join("transcripts"),
            site.state("linked").join("transcripts"),
        )
        .unwrap();
        symlink(
            site.home.path().join("away"),
            site.home.path().join("profiles/link"),
        )
        .unwrap();
        fs::create_dir_all(site.home.path().join("profiles/new")).unwrap();

        let pending = site.state("one").join("speech/pending");
        site.file(&pending.join(&clip), b"sound", long);
        site.file(
            &pending.join("b".repeat(32) + ".wav"),
            b"sound",
            Duration::ZERO,
        );
        let logs = site.state("one").join("logs");
        let today = jiff::ZonedDateTime::now().date();
        site.file(&logs.join(day), b"{}\n", long);
        site.file(&logs.join(format!("{today}/web.jsonl")), b"{}\n", long);
        site.sweep();
        assert_eq!(names(&pending), ["b".repeat(32) + ".wav"]);
        assert_eq!(names(&logs), [today.to_string()]);
        for folder in ["speech/pending", "logs"] {
            assert!(away.join(folder).join(&clip).exists());
            assert!(away.join(folder).join(day).exists());
        }
        assert!(transcript.exists());
        assert!(names(&site.home.path().join("profiles/new")).is_empty());
    }
}
