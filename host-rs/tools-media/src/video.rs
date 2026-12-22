//! What is worked out about a video: its length, its parts, its loud and quiet moments, and the words
//! for all of it.

use std::{fs::File, io, os::unix::fs::FileExt as _, path::Path};

use jarvis_system::file;
use serde_json::Value;

use crate::{
    Failed,
    facts::{FACTS, say},
};

/// What FFprobe found in a video.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Probe {
    pub seconds: f64,
    pub pictures: bool,
    pub sound: bool,
}

/// What the video's site says about it. Every word is the site's.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Facts {
    title: String,
    channel: String,
    uploaded: String,
    views: Option<u64>,
    likes: Option<u64>,
    comments: Option<u64>,
}

fn whole(seconds: f64) -> u64 {
    // From below zero this gives zero.
    #[expect(
        clippy::cast_possible_truncation,
        clippy::cast_sign_loss,
        reason = "a length of time"
    )]
    let whole = seconds as u64;
    whole
}

/// `4:07`, or `1:02:30` from an hour.
pub fn clock(seconds: f64) -> String {
    let whole = whole(seconds);
    let (hours, minutes, seconds) = (whole / 3600, whole / 60 % 60, whole % 60);
    if hours > 0 {
        format!("{hours}:{minutes:02}:{seconds:02}")
    } else {
        format!("{minutes}:{seconds:02}")
    }
}

/// A frame's name, in characters that a picture's name may have.
pub fn frame_name(seconds: f64) -> String {
    let whole = whole(seconds);
    format!("frame at {}m{:02}s", whole / 60, whole % 60)
}

/// The part to watch of a video that is `seconds` long, as its start and its end.
pub fn window(seconds: f64, start: Option<u32>, end: Option<u32>) -> Result<(f64, f64), Failed> {
    let refused = |name, length: f64| {
        Err(Failed::Said(say(
            "watch",
            name,
            &[("length", &clock(length))],
        )))
    };
    let start = f64::from(start.unwrap_or(0));
    let end = end.map_or(seconds, |end| f64::from(end).min(seconds));
    if start >= seconds {
        refused("late_start", seconds)
    } else if end <= start {
        refused("early_end", 0.0)
    } else if end - start > f64::from(FACTS.limits.watched_s) {
        refused("too_long", end - start)
    } else {
        Ok((start, end))
    }
}

/// `count` moments spread evenly over a part, each in the middle of its share.
pub fn moments((start, end): (f64, f64), count: u32) -> Vec<f64> {
    let share = (end - start) / f64::from(count);
    (0..count)
        .map(|index| start + share * (f64::from(index) + 0.5))
        .collect()
}

/// Reads FFprobe's answer. None when it found nothing that can be seen or heard.
pub fn probe(said: &str) -> Option<Probe> {
    let said: Value = serde_json::from_str(&said[said.find('{')?..]).ok()?;
    let streams = said["streams"].as_array().map_or(&[][..], Vec::as_slice);
    let of = |kind: &'static str| {
        streams
            .iter()
            .filter(move |stream| stream["codec_type"] == kind)
    };
    // A cover is a picture, not a video.
    let cover = |stream: &&Value| {
        !matches!(
            &stream["disposition"]["attached_pic"],
            Value::Null | Value::Bool(false)
        ) && stream["disposition"]["attached_pic"] != 0
    };
    let found = Probe {
        seconds: match &said["format"]["duration"] {
            Value::String(text) => text.trim().parse().ok()?,
            other => other.as_f64()?,
        },
        pictures: of("video").any(|stream| !cover(&stream)),
        sound: of("audio").next().is_some(),
    };
    let readable = found.seconds.is_finite() && found.seconds > 0.0;
    (readable && (found.pictures || found.sound)).then_some(found)
}

impl Facts {
    /// Reads what yt-dlp printed: one JSON object. Anything that is missing is left out.
    pub fn read(said: &str) -> Self {
        let Ok(Value::Object(said)) = serde_json::from_str(said) else {
            return Self::default();
        };
        let text = |name: &str, most: usize| -> String {
            let text = match said.get(name) {
                Some(Value::String(text)) => text.clone(),
                Some(Value::Number(number)) if number.as_f64() != Some(0.0) => number.to_string(),
                _ => String::new(),
            };
            text.chars().take(most).collect()
        };
        let count = |name: &str| said.get(name).and_then(Value::as_u64);
        let mut channel = text("channel", 120);
        if channel.is_empty() {
            channel = text("uploader", 120);
        }
        let day = text("upload_date", 9);
        let uploaded = match day.len() == 8 && day.bytes().all(|digit| digit.is_ascii_digit()) {
            true => format!("{}-{}-{}", &day[..4], &day[4..6], &day[6..]),
            false => String::new(),
        };
        Self {
            title: text("title", 300),
            channel,
            uploaded,
            views: count("view_count"),
            likes: count("like_count"),
            comments: count("comment_count"),
        }
    }
}

/// `1,234`, or `1.5 million`.
fn amount(number: u64) -> String {
    const MILLION: u64 = 1_000_000;
    if number >= MILLION {
        #[expect(
            clippy::cast_precision_loss,
            reason = "one digit after the point is shown"
        )]
        let millions = number as f64 / MILLION as f64;
        return format!("{millions:.1} million").replace(".0 ", " ");
    }
    let digits = number.to_string();
    let mut grouped = String::new();
    for (at, digit) in digits.chars().enumerate() {
        if at > 0 && (digits.len() - at).is_multiple_of(3) {
            grouped.push(',');
        }
        grouped.push(digit);
    }
    grouped
}

/// One line on the video: what its site says, then what was measured here. `cuts` are counted in the
/// part that was watched.
pub fn line(facts: &Facts, probe: Probe, cuts: Option<usize>, site: &str) -> String {
    let mut head = Vec::new();
    if !facts.title.is_empty() {
        head.push(format!("\"{}\"", facts.title));
    }
    if !facts.channel.is_empty() {
        head.push(format!("by {}", facts.channel));
    }
    if !site.is_empty() {
        head.push(format!("on {site}"));
    }
    let mut said = vec![format!("{} long", clock(probe.seconds))];
    if !facts.uploaded.is_empty() {
        said.push(format!("uploaded {}", facts.uploaded));
    }
    let counts = [
        (facts.views, "views"),
        (facts.likes, "likes"),
        (facts.comments, "comments"),
    ];
    for (count, word) in counts {
        said.extend(count.map(|count| format!("{} {word}", amount(count))));
    }
    said.extend(cuts.map(|cuts| format!("{cuts} cuts between shots in the part watched")));
    let (head, said) = (head.join(" "), said.join(", "));
    if head.is_empty() {
        format!("Video: {said}.")
    } else {
        format!("Video {head}: {said}.")
    }
}

/// The sound of a video as FFmpeg wrote it: samples of 16 bits. An hour of it is 115 MB, so only the
/// part being looked at is read.
pub struct Sound {
    file: Option<File>,
    pub samples: usize,
}

impl Sound {
    pub fn open(path: &Path) -> Self {
        let limits = &FACTS.limits;
        let most = (limits.watched_s as usize + 60) * limits.sound_hz * 2;
        let size = |file: &File| usize::try_from(file.metadata().ok()?.len()).ok();
        let found = file::written(path).and_then(|file| Some((size(&file)?, file)));
        match found {
            Some((size, file)) if size <= most => Self {
                file: Some(file),
                samples: size / 2,
            },
            _ => Self {
                file: None,
                samples: 0,
            },
        }
    }

    fn read(&self, from: usize, to: usize) -> io::Result<Vec<i16>> {
        let mut bytes = vec![0; (to - from) * 2];
        if let Some(file) = &self.file {
            file.read_exact_at(&mut bytes, from as u64 * 2)?;
        }
        Ok(bytes
            .as_chunks()
            .0
            .iter()
            .copied()
            .map(i16::from_le_bytes)
            .collect())
    }

    /// Where the piece that begins at `first` ends: at the quietest tenth of a second near its mark,
    /// so that a word is rarely cut in two.
    pub fn end_of_piece(&self, first: usize) -> io::Result<usize> {
        let limits = &FACTS.limits;
        let (step, search) = (
            limits.piece_s * limits.sound_hz,
            limits.search_s * limits.sound_hz,
        );
        let tenth = limits.sound_hz / 10;
        if self.samples - first <= step + search {
            return Ok(self.samples);
        }
        let mark = first + step;
        let (low, high) = (mark - search, self.samples.min(mark + search));
        let near = self.read(low, high)?;
        let tenths = near.chunks_exact(tenth).enumerate();
        let quietest = tenths.min_by_key(|(_, tenth)| power(tenth));
        Ok(low + quietest.map_or(0, |(at, _)| at) * tenth + tenth / 2)
    }

    /// Whether a piece is too quiet all through to hold speech.
    pub fn is_quiet(&self, first: usize, end: usize) -> io::Result<bool> {
        if end <= first {
            return Ok(true);
        }
        #[expect(
            clippy::cast_precision_loss,
            reason = "a loudness needs no more digits"
        )]
        let mean = power(&self.read(first, end)?) as f64 / (end - first) as f64;
        Ok(mean.sqrt() < FACTS.limits.quiet)
    }
}

fn power(samples: &[i16]) -> u64 {
    samples
        .iter()
        .map(|sample| u64::from(sample.unsigned_abs()).pow(2))
        .sum()
}
