//! The recordings of an account, beside its transcripts: what waits until its request is sent, and
//! replies that were spoken. A worker can write in these folders, so each is held open while it is
//! worked in and nothing is reached through a link (`webchat/speech.py`).

use std::{
    io::{self, Read as _, Write as _},
    os::unix::fs::FileExt as _,
    path::Path,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use jarvis_contracts::{Json, LIMITS};
use jarvis_records::transcript::Transcript;
use regex_lite::Regex;
use rustix::fs::{FileType, Mode, OFlags, fsync};

use super::sound;
use crate::store::{
    hex,
    inside::{Inside, made},
    random,
};

const SPEECH: Json = LIMITS.at("speech");
const SPEECHES: &str = "state/jarvis/speech";
const PENDING: &str = "pending";
/// How long a recording waits for its request.
const WAITS: Duration = Duration::from_secs(SPEECH.at("unsent_s").whole() as u64);
const MOST_WAITING: usize = SPEECH.at("unsent").whole();
/// A kept reply that is larger is not ours.
const LARGEST: u64 = 64 * 1024 * 1024;
const PRIVATE: Mode = Mode::RUSR.union(Mode::WUSR);
/// A recording or its words, also one whose writer was stopped in the middle.
const WAITING: &str = r"^.+\.(?:wav|txt)(?:\.[0-9a-f]{32})?$";

fn chance() -> io::Result<String> {
    Ok(hex(&random::<16>().map_err(io::Error::other)?))
}

fn folder(profile: &Path, name: &str) -> io::Result<Inside> {
    made(profile, ["state", "jarvis", "speech", name])
}

/// Writes a file whole, so that a reader sees none or all of it.
fn write(folder: &Inside, name: &str, data: &[u8]) -> io::Result<()> {
    let new = format!(".{name}.{}", chance()?);
    let flags = OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL;
    let mut file = folder.file_with(&new, flags, PRIVATE)?;
    let written = file
        .write_all(data)
        .and_then(|()| Ok(fsync(&file)?))
        .and_then(|()| folder.rename(&new, name));
    if written.is_err() {
        let _ = folder.remove(&*new); // what counts is the error
    }
    written
}

/// The regular files of a folder and when each was changed.
fn files(folder: &Inside) -> io::Result<Vec<(i64, String)>> {
    let mut files = Vec::new();
    for name in folder.names()? {
        let Some(name) = name.ok().and_then(|name| String::from_utf8(name).ok()) else {
            continue;
        };
        if let Ok(info) = folder.info(&*name)
            && FileType::from_raw_mode(info.st_mode) == FileType::RegularFile
        {
            files.push((
                info.st_mtime * 1000 + info.st_mtime_nsec as i64 / 1_000_000,
                name,
            ));
        }
    }
    Ok(files)
}

/// Keeps a recording and its words until its request is sent, and returns its name. When it cannot,
/// nothing of it is kept.
pub fn until_sent(profile: &Path, pcm: &[u8], words: &str) -> io::Result<String> {
    let clip = chance()?;
    let pending = folder(profile, PENDING)?;
    expire(&pending)?;
    let (wav, txt) = (format!("{clip}.wav"), format!("{clip}.txt"));
    write(&pending, &wav, &sound::wav(pcm, sound::RATE as u32))?;
    if let Err(error) = write(&pending, &txt, words.as_bytes()) {
        let _ = pending.remove(&*wav); // nobody hears of it
        return Err(error);
    }
    trim(&pending)?;
    Ok(clip)
}

/// Deletes what waited too long for its request.
fn expire(pending: &Inside) -> io::Result<()> {
    let waiting = Regex::new(WAITING).expect("it is one");
    let now = SystemTime::now().duration_since(UNIX_EPOCH);
    let oldest = now.unwrap_or_default().saturating_sub(WAITS).as_millis() as i64;
    for (changed, name) in files(pending)? {
        if changed < oldest && waiting.is_match(&name) {
            let _ = pending.remove(&*name); // another may have deleted it
        }
    }
    Ok(())
}

/// Deletes the recordings of an account that waited too long. None were ever kept in a folder that is
/// not there, and nothing is done behind a link.
pub fn forget_unsent(profile: &Path) -> io::Result<()> {
    expire(&Inside::open(profile, &format!("{SPEECHES}/{PENDING}"))?)
}

/// When a recording of a chat was last changed, if it has any.
pub fn changed(profile: &Path, session: &str) -> io::Result<Option<SystemTime>> {
    let folder = match Inside::open(profile, &format!("{SPEECHES}/{session}")) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        folder => folder?,
    };
    let newest = files(&folder)?
        .into_iter()
        .map(|(changed, _)| changed)
        .max();
    let newest = newest.and_then(|at| u64::try_from(at).ok());
    Ok(newest.map(|at| UNIX_EPOCH + Duration::from_millis(at)))
}

/// Compresses the recordings of a chat that is quiet. One that cannot be stays as it is.
pub fn freeze(profile: &Path, session: &str) -> io::Result<()> {
    let folder = Inside::open(profile, &format!("{SPEECHES}/{session}"))?;
    for (_, name) in files(&folder)? {
        if let Some(stem) = name.strip_suffix(".wav") {
            pack(&folder, &name, stem)?;
        }
    }
    Ok(())
}

fn pack(folder: &Inside, name: &str, stem: &str) -> io::Result<()> {
    let wav = folder.file(name, OFlags::RDONLY)?;
    let mut head = [0; 28];
    if !wav.metadata()?.is_file() || wav.read_at(&mut head, 0)? < head.len() || !is_wav(&head) {
        return Ok(());
    }
    // Its name keeps the rate, which Opus does not.
    let rate = u32::from_le_bytes([head[24], head[25], head[26], head[27]]);
    let new = format!(".{stem}.{}", chance()?);
    let flags = OFlags::RDWR | OFlags::CREATE | OFlags::EXCL;
    let opus = folder.file_with(&new, flags, PRIVATE)?;
    let is_made = sound::packed(wav, &opus) && opus.metadata()?.len() > 0;
    if !is_made || folder.rename(&new, &format!("{stem}.{rate}.opus")).is_err() {
        return folder.remove(&*new);
    }
    folder.remove(name)
}

fn is_wav(head: &[u8]) -> bool {
    head.starts_with(b"RIFF") && head[8..].starts_with(b"WAVEfmt ")
}

/// Deletes the oldest recordings that wait, when there are too many.
fn trim(pending: &Inside) -> io::Result<()> {
    let mut clips = files(pending)?;
    clips.retain(|(_, name)| name.ends_with(".wav"));
    clips.sort();
    for (_, name) in &clips[..clips.len().saturating_sub(MOST_WAITING)] {
        let _ = pending.remove(&**name);
        let _ = pending.remove(format!("{}.txt", name.trim_end_matches(".wav")));
    }
    Ok(())
}

/// The recording `file` of a reply. One that was compressed since its chat went quiet is restored.
pub fn reply(profile: &Path, session: &str, file: &str) -> io::Result<Vec<u8>> {
    let folder = folder(profile, session)?;
    if !folder.has(file) {
        restore(&folder, file)?;
    }
    let opened = folder.file(file, OFlags::RDONLY)?;
    let about = opened.metadata()?;
    if !about.is_file() || about.len() > LARGEST {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let mut whole = Vec::with_capacity(about.len() as usize);
    opened.take(LARGEST + 1).read_to_end(&mut whole)?;
    Ok(whole)
}

fn restore(folder: &Inside, file: &str) -> io::Result<()> {
    let none = || io::Error::from(io::ErrorKind::NotFound);
    let stem = file.strip_suffix(".wav").ok_or_else(none)?;
    let rate = |name: &str| {
        let rate = name
            .strip_prefix(stem)?
            .strip_prefix('.')?
            .strip_suffix(".opus")?;
        let is_rate = (4..=6).contains(&rate.len())
            && !rate.starts_with('0')
            && rate.bytes().all(|digit| digit.is_ascii_digit());
        is_rate.then(|| rate.to_owned())
    };
    let packed = files(folder)?
        .into_iter()
        .find_map(|(_, name)| Some((rate(&name)?, name)));
    let (rate, packed) = packed.ok_or_else(none)?;
    let opus = folder.file(&packed, OFlags::RDONLY)?;
    let new = format!(".{file}.{}", chance()?);
    let flags = OFlags::RDWR | OFlags::CREATE | OFlags::EXCL;
    let wav = folder.file_with(&new, flags, PRIVATE)?;
    let is_made = sound::unpacked(opus, &wav, &rate) && wav.metadata()?.len() > 0;
    if !is_made || folder.rename(&new, file).is_err() {
        let _ = folder.remove(&*new);
        return Err(none());
    }
    folder.remove(&*packed)
}

/// Keeps a reply that was spoken, and names it in the transcript of its chat.
pub fn keep_reply(profile: &Path, session: &str, file: &str, wav: &[u8]) -> io::Result<()> {
    write(&folder(profile, session)?, file, wav)?;
    // It is kept: a line that fails takes nothing back.
    let line = Transcript::of(profile, session)
        .and_then(|kept| kept.speech("reply", &format!("speech/{session}/{file}")));
    line.map_err(io::Error::other)
}

#[cfg(test)]
mod tests {
    use std::{
        fs,
        os::unix::fs::{PermissionsExt as _, symlink},
    };

    use tempfile::TempDir;

    use super::*;

    const SESSION: &str = "20261223-101112-abcdef";

    #[test]
    fn a_recording_waits_for_its_request_and_the_oldest_go() {
        let home = TempDir::new().unwrap();
        let profile = home.path().join("one");
        let clip = until_sent(&profile, b"sound!", "some words").unwrap();
        let pending = profile.join("state/jarvis/speech/pending");
        let wav = pending.join(format!("{clip}.wav"));
        assert_eq!(fs::read(&wav).unwrap(), sound::wav(b"sound!", 16_000));
        assert_eq!(
            fs::metadata(&wav).unwrap().permissions().mode() & 0o777,
            0o600
        );
        let words = pending.join(format!("{clip}.txt"));
        assert_eq!(fs::read_to_string(&words).unwrap(), "some words");

        let old = SystemTime::now() - WAITS - Duration::from_secs(60);
        for file in [&wav, &words, &pending.join("notes")] {
            let open = fs::File::options()
                .create(true)
                .append(true)
                .open(file)
                .unwrap();
            open.set_modified(old).unwrap();
        }
        let clips: Vec<_> = (0..MOST_WAITING + 2)
            .map(|number| {
                let clip = until_sent(&profile, b"sound!", "").unwrap();
                let file = fs::File::options()
                    .append(true)
                    .open(pending.join(format!("{clip}.wav")))
                    .unwrap();
                let at = SystemTime::now() - Duration::from_secs(1000 - number as u64);
                file.set_modified(at).unwrap();
                clip
            })
            .collect();
        assert!(!wav.exists() && !words.exists());
        assert!(pending.join("notes").exists());
        for (number, clip) in clips.iter().enumerate() {
            let is_there = number >= 2;
            assert_eq!(pending.join(format!("{clip}.wav")).exists(), is_there);
            assert_eq!(pending.join(format!("{clip}.txt")).exists(), is_there);
        }
    }

    #[test]
    fn nothing_is_kept_or_read_through_a_link() {
        let home = TempDir::new().unwrap();
        let (profile, other) = (home.path().join("one"), home.path().join("other"));
        fs::create_dir_all(&other).unwrap();
        fs::create_dir_all(profile.join("state/jarvis/speech")).unwrap();
        symlink(&other, profile.join("state/jarvis/speech/pending")).unwrap();
        assert!(until_sent(&profile, b"sound!", "words").is_err());
        symlink(&other, profile.join("state/jarvis/speech").join(SESSION)).unwrap();
        fs::write(other.join("reply-1.wav"), b"private").unwrap();
        assert!(reply(&profile, SESSION, "reply-1.wav").is_err());
        assert!(keep_reply(&profile, SESSION, "reply-2.wav", b"wav").is_err());
        assert_eq!(fs::read_dir(&other).unwrap().count(), 1);
    }

    #[test]
    fn a_file_larger_than_any_reply_is_not_read() {
        let home = TempDir::new().unwrap();
        let profile = home.path().join("one");
        keep_reply(&profile, SESSION, "reply-1.wav", b"wav").unwrap();
        let file = profile.join(format!("state/jarvis/speech/{SESSION}/reply-1.wav"));
        let file = fs::File::options().write(true).open(file).unwrap();
        file.set_len(LARGEST).unwrap(); // it takes no room on the disk
        assert!(reply(&profile, SESSION, "reply-1.wav").is_ok());
        file.set_len(LARGEST + 1).unwrap();
        assert!(reply(&profile, SESSION, "reply-1.wav").is_err());
    }

    #[test]
    fn a_reply_is_read_again_and_named_in_its_transcript() {
        let home = TempDir::new().unwrap();
        let profile = home.path().join("one");
        assert!(reply(&profile, SESSION, "reply-1.wav").is_err());
        keep_reply(&profile, SESSION, "reply-1.wav", b"wav").unwrap();
        assert_eq!(reply(&profile, SESSION, "reply-1.wav").unwrap(), b"wav");
        let lines = profile.join(format!("state/jarvis/transcripts/{SESSION}.jsonl"));
        let line: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(lines).unwrap()).unwrap();
        assert_eq!(line["subtype"], "speech");
        assert_eq!(line["kind"], "reply");
        assert_eq!(line["file"], format!("speech/{SESSION}/reply-1.wav"));
    }
}
