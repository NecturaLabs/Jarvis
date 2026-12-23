//! Sound as the page sends and plays it: WAV files, and Ogg Opus by FFmpeg.

use std::{
    fs::File,
    process::{Command, Stdio},
    time::Duration,
};

use bytes::Bytes;
use jarvis_contracts::{Json, LIMITS};
use tokio::{io::AsyncWriteExt as _, sync::Semaphore, time::timeout};

const AUDIO: Json = LIMITS.at("audio");
/// Samples of 16 bits a second, of one channel: what the page records.
pub const RATE: usize = AUDIO.at("rate_hz").whole();
const LONGEST: usize = AUDIO.at("recording_s").whole() * RATE;
/// 0.3 seconds.
const SHORTEST: usize = RATE * 3 / 10;
/// A recording of the longest length, with the head of its file.
pub const LARGEST: usize = 44 + LONGEST * 2;
const PCM: u16 = 1;
const EXTENSIBLE: u16 = 0xFFFE;
/// How a file that is `EXTENSIBLE` says that it is PCM.
const PCM_FORMAT: [u8; 16] = [1, 0, 0, 0, 0, 0, 16, 0, 128, 0, 0, 170, 0, 56, 155, 113];

const BASE: [&str; 6] = [
    "-nostdin",
    "-hide_banner",
    "-loglevel",
    "error",
    "-threads",
    "1",
];
/// Mono speech: near the original to the ear, at about a twelfth of a WAV.
const TO_OPUS: [&str; 12] = [
    "-map_metadata",
    "-1",
    "-ac",
    "1",
    "-c:a",
    "libopus",
    "-b:a",
    "32k",
    "-application",
    "voip",
    "-f",
    "ogg",
];
const ENCODING: Duration = Duration::from_secs(120);
/// How much of the page's speech is encoded at once, beside games.
static ENCODERS: Semaphore = Semaphore::const_new(2);

fn number<const N: usize>(data: &[u8], at: usize) -> Option<[u8; N]> {
    data.get(at..at + N)?.try_into().ok()
}

/// The samples of a page's recording, if it is one: 16 kHz, one channel, 16 bits, 0.3 seconds to 5
/// minutes.
pub fn recording(file: &[u8]) -> Option<&[u8]> {
    if file.len() > LARGEST || !file.starts_with(b"RIFF") {
        return None;
    }
    let size = u32::from_le_bytes(number(file, 4)?) as usize;
    let body = file.get(8..)?;
    let mut rest = body[..body.len().min(size)].strip_prefix(b"WAVE")?;
    let mut is_ours = false;
    loop {
        let name: [u8; 4] = number(rest, 0)?;
        let size = u32::from_le_bytes(number(rest, 4)?) as usize;
        let body = rest.get(8..)?;
        let chunk = &body[..body.len().min(size)];
        match &name {
            b"fmt " => is_ours = is_plain(chunk)?,
            b"data" => {
                let is_long_enough = (SHORTEST..=LONGEST).contains(&(chunk.len() / 2));
                let is_whole = chunk.len().is_multiple_of(2);
                return (is_ours && is_whole && is_long_enough).then_some(chunk);
            }
            _ => {}
        }
        rest = body.get(size.checked_add(size % 2)?..)?;
    }
}

/// Whether a file with this head has the samples the page records. Nothing when it can have none.
fn is_plain(head: &[u8]) -> Option<bool> {
    let kind = u16::from_le_bytes(number(head, 0)?);
    let channels = u16::from_le_bytes(number(head, 2)?);
    let rate = u32::from_le_bytes(number(head, 4)?);
    let bits = u16::from_le_bytes(number(head, 14)?);
    match kind {
        PCM => {}
        EXTENSIBLE if number(head, 24)? == PCM_FORMAT => {}
        _ => return None,
    }
    Some(channels == 1 && rate as usize == RATE && bits.div_ceil(8) == 2)
}

/// Samples of 16 bits and one channel as a WAV file.
pub fn wav(pcm: &[u8], rate: u32) -> Vec<u8> {
    let size = u32::try_from(pcm.len()).unwrap_or(u32::MAX - 36);
    let mut file = Vec::with_capacity(44 + pcm.len());
    file.extend_from_slice(b"RIFF");
    file.extend_from_slice(&(36 + size).to_le_bytes());
    file.extend_from_slice(b"WAVEfmt ");
    file.extend_from_slice(&16_u32.to_le_bytes());
    file.extend_from_slice(&PCM.to_le_bytes());
    file.extend_from_slice(&1_u16.to_le_bytes());
    file.extend_from_slice(&rate.to_le_bytes());
    file.extend_from_slice(&(rate * 2).to_le_bytes());
    file.extend_from_slice(&2_u16.to_le_bytes());
    file.extend_from_slice(&16_u16.to_le_bytes());
    file.extend_from_slice(b"data");
    file.extend_from_slice(&size.to_le_bytes());
    file.extend_from_slice(pcm);
    file
}

/// A WAV file as Ogg Opus, a twentieth of its size. Nothing when FFmpeg cannot do that.
pub async fn opus(wav: &Bytes) -> Option<Vec<u8>> {
    let _place = ENCODERS.acquire().await.ok()?;
    let mut ffmpeg = tokio::process::Command::new("ffmpeg")
        .args(BASE)
        .args(["-f", "wav", "-i", "pipe:0"])
        .args(TO_OPUS)
        .arg("pipe:1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .ok()?;
    let mut takes = ffmpeg.stdin.take()?;
    let wav = wav.clone();
    let gives = async move {
        let _ = takes.write_all(&wav).await; // it says itself how that ended
    };
    let (done, ()) = timeout(ENCODING, async {
        tokio::join!(ffmpeg.wait_with_output(), gives)
    })
    .await
    .ok()?;
    let done = done.ok()?;
    (done.status.success() && !done.stdout.is_empty()).then_some(done.stdout)
}

/// Makes a WAV file at `rate` of an Ogg Opus one. Both are open, and FFmpeg is given no name that
/// somebody could have taken.
pub fn unpacked(opus: File, wav: &File, rate: &str) -> bool {
    let Ok(wav) = wav.try_clone() else {
        return false;
    };
    // `timeout` ends one that hangs, as a page waits for it on this thread.
    let done = Command::new("timeout")
        .arg(ENCODING.as_secs().to_string())
        .arg("ffmpeg")
        .args(BASE)
        .args(["-y", "-f", "ogg", "-i", "/proc/self/fd/0"])
        .args(["-map_metadata", "-1", "-fflags", "+bitexact"])
        .args(["-ac", "1", "-ar", rate, "-c:a", "pcm_s16le", "-f", "wav"])
        .arg("/proc/self/fd/1")
        .stdin(opus)
        .stdout(wav)
        .stderr(Stdio::null())
        .status();
    done.is_ok_and(|done| done.success())
}

/// Makes an Ogg Opus file of a WAV one, as `unpacked` does the other way.
pub fn packed(wav: File, opus: &File) -> bool {
    let Ok(opus) = opus.try_clone() else {
        return false;
    };
    let done = Command::new("timeout")
        .arg(ENCODING.as_secs().to_string())
        .arg("ffmpeg")
        .args(BASE)
        .args(["-y", "-f", "wav", "-i", "/proc/self/fd/0"])
        .args(TO_OPUS)
        .arg("/proc/self/fd/1")
        .stdin(wav)
        .stdout(opus)
        .stderr(Stdio::null())
        .status();
    done.is_ok_and(|done| done.success())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_recording_is_read_as_it_was_written() {
        let pcm = vec![7; SHORTEST * 2];
        let file = wav(&pcm, 16_000);
        assert_eq!(recording(&file), Some(&pcm[..]));
        let with_more = [
            &file[..36],
            b"LIST\x03\0\0\0abc\0",
            &file[36..],
            b"id3 \0\0\0\0",
        ]
        .concat();
        assert_eq!(recording(&with_more), None, "its size leaves the end out");
        let mut with_more = with_more;
        let size = u32::try_from(with_more.len()).unwrap() - 8;
        with_more[4..8].copy_from_slice(&size.to_le_bytes());
        assert_eq!(recording(&with_more), Some(&pcm[..]));
        for cut in 0..44 {
            assert_eq!(recording(&file[..cut]), None, "{cut}");
        }
        for (at, byte) in [(0, b'X'), (8, b'X'), (20, 3), (22, 2), (24, 0), (34, 8)] {
            let mut broken = file.clone();
            broken[at] = byte;
            assert_eq!(recording(&broken), None, "{at}");
        }
    }

    #[test]
    fn a_recording_has_a_shortest_and_a_longest_length() {
        for (samples, is_one) in [
            (SHORTEST - 1, false),
            (SHORTEST, true),
            (LONGEST, true),
            (LONGEST + 1, false),
        ] {
            let file = wav(&vec![0; samples * 2], 16_000);
            assert_eq!(recording(&file).is_some(), is_one, "{samples}");
        }
        assert!(recording(&wav(&vec![0; SHORTEST * 2 + 1], 16_000)).is_none());
    }
}
