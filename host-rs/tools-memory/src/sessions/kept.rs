//! The files of the transcripts. A folder or a file that is a link is not read.

use std::{
    collections::HashMap,
    ffi::OsStr,
    fs::{self, File},
    io::{self, Read as _},
    os::{fd::OwnedFd, unix::fs::FileExt as _},
    path::Path,
};

use jarvis_system::file::open_regular_in;
use rustix::{
    fs::{CWD, Dir, Mode, OFlags, openat},
    io::Errno,
};
use ruzstd::decoding::{BlockDecodingStrategy, FrameDecoder};

use super::words::LIMITS;

const PLAIN: &str = "jsonl";
/// Of a session that was quiet for long.
const COLD: &str = "jsonl.zst";
/// Bytes of text that a block of a compressed file has at most.
const LARGEST_BLOCK: u64 = 128 * 1024;
/// Letters of a session's tag: the last ones of its name.
const TAG: usize = 6;

pub struct Session {
    pub name: String,
    ending: &'static str,
}

impl Session {
    pub fn tag(&self) -> &str {
        tag(&self.name)
    }
}

pub fn tag(session: &str) -> &str {
    &session[session.len() - TAG..]
}

/// Whether this is the name of a session: a day, a time and six hex digits.
pub fn is_session(name: &str) -> bool {
    let mut parts = name.split('-');
    let mut next = |length: usize, fits: fn(&u8) -> bool| {
        let part = parts.next();
        part.is_some_and(|part| part.len() == length && part.bytes().all(|byte| fits(&byte)))
    };
    let is_name = next(8, u8::is_ascii_digit)
        && next(6, u8::is_ascii_digit)
        && next(TAG, |byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'));
    is_name && parts.next().is_none()
}

/// A folder of transcripts with its sessions, the newest first.
pub struct Kept {
    folder: Option<OwnedFd>,
    pub sessions: Vec<Session>,
}

impl Kept {
    /// Holds none when the folder is not there or is a link. It is opened once: what is put in its
    /// place later is not read.
    pub fn open(path: &Path) -> io::Result<Self> {
        let none = Self {
            folder: None,
            sessions: Vec::new(),
        };
        let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
        let folder = match openat(CWD, path, flags, Mode::empty()) {
            Ok(folder) => folder,
            Err(Errno::NOENT) => return Ok(none),
            Err(_) if fs::symlink_metadata(path).is_ok_and(|found| found.is_symlink()) => {
                return Ok(none);
            }
            Err(error) => return Err(error.into()),
        };
        // One that was put back while its compressed copy stayed is read once, as it was put back.
        let mut found: HashMap<String, &'static str> = HashMap::new();
        for entry in Dir::read_from(&folder)? {
            let entry = entry?;
            let Some((name, ending)) = entry
                .file_name()
                .to_str()
                .ok()
                .and_then(|name| name.split_once('.'))
            else {
                continue;
            };
            let ending = [PLAIN, COLD].into_iter().find(|known| *known == ending);
            if let Some(ending) = ending.filter(|_| is_session(name)) {
                let known = found.entry(name.to_owned()).or_insert(ending);
                if ending == PLAIN {
                    *known = ending;
                }
            }
        }
        let mut sessions: Vec<_> = found
            .into_iter()
            .map(|(name, ending)| Session { name, ending })
            .collect();
        sessions.sort_unstable_by(|one, other| other.name.cmp(&one.name));
        Ok(Self {
            folder: Some(folder),
            sessions,
        })
    }

    /// The end of a transcript, at most `most` bytes of it. Nothing when it cannot be read, or once
    /// `is_over` says that no more is to be done.
    pub fn end(&self, session: &Session, most: u64, is_over: &dyn Fn() -> bool) -> End {
        let name = format!("{}.{}", session.name, session.ending);
        let folder = self.folder.as_ref();
        let file = folder.and_then(|folder| open_regular_in(folder, OsStr::new(&name), false).ok());
        file.and_then(|file| {
            if session.ending == COLD {
                let packed = packed(file)?;
                let (whole, unpacked) = thawed(&packed, u64::MAX, is_over);
                let mut end = whole.map_or_else(End::default, |whole| {
                    let most = usize::try_from(most).unwrap_or(usize::MAX);
                    let start = whole.len().saturating_sub(most);
                    End::new(whole, start)
                });
                if end.bytes.is_empty() {
                    end.took = unpacked;
                }
                end.took = end.took.max(packed.len() as u64);
                Some(end)
            } else {
                plain(&file, most).ok()
            }
        })
        .unwrap_or_default()
    }

    /// The start of a transcript, at most `most` bytes of it, without a line that goes on after them.
    /// Nothing when it cannot be read, or once `is_over` says that no more is to be done.
    pub fn start(&self, session: &Session, most: u64, is_over: &dyn Fn() -> bool) -> Vec<u8> {
        let name = format!("{}.{}", session.name, session.ending);
        let folder = self.folder.as_ref();
        let file = folder.and_then(|folder| open_regular_in(folder, OsStr::new(&name), false).ok());
        let read = |file: File| {
            let mut text = Vec::new();
            if session.ending == COLD {
                text = thawed(&packed(file)?, most, is_over).0?;
            } else {
                file.take(most + 1).read_to_end(&mut text).ok()?;
            }
            let most = usize::try_from(most).unwrap_or(usize::MAX);
            if text.len() > most {
                let end = text[..most].iter().rposition(|byte| *byte == b'\n');
                text.truncate(end.map_or(0, |end| end + 1));
            }
            Some(text)
        };
        file.and_then(read).unwrap_or_default()
    }
}

/// What was read of a transcript.
#[derive(Default)]
pub struct End {
    bytes: Vec<u8>,
    /// Where the first whole line begins in the part that was asked for.
    lines: usize,
    took: u64,
}

impl End {
    /// The part of `bytes` from `start` on. A line that began before it is left out.
    fn new(bytes: Vec<u8>, start: usize) -> Self {
        let is_cut = start > 0 && start < bytes.len() && bytes[start - 1] != b'\n';
        let lines = if is_cut {
            let next = bytes[start..].iter().position(|byte| *byte == b'\n');
            next.map_or(bytes.len(), |next| start + next + 1)
        } else {
            start
        };
        let took = (bytes.len() - start) as u64;
        Self { bytes, lines, took }
    }

    /// How much of what may be read this took. A compressed one that came to nothing took it, too.
    pub fn size(&self) -> u64 {
        self.took
    }

    pub fn lines(&self) -> impl DoubleEndedIterator<Item = &[u8]> {
        let lines = self.bytes[self.lines..].split(|byte| *byte == b'\n');
        lines.filter(|line| !line.is_empty())
    }
}

fn plain(file: &File, most: u64) -> io::Result<End> {
    let size = file.metadata()?.len();
    // With the byte before it, which says whether a line begins there.
    let start = size.saturating_sub(most.saturating_add(1));
    let mut bytes = vec![0; usize::try_from(size - start).unwrap_or_default()];
    file.read_exact_at(&mut bytes, start)?;
    let start = usize::from(size > most);
    Ok(End::new(bytes, start))
}

fn packed(file: File) -> Option<Vec<u8>> {
    let size = file.metadata().ok()?.len();
    if size > LIMITS.thawed_bytes {
        return None;
    }
    let mut packed = Vec::new();
    file.take(size).read_to_end(&mut packed).ok()?;
    Some(packed)
}

/// The text of a compressed transcript, and about how many bytes were unpacked for it. `None` when it
/// cannot be read or is longer than one of ours. As in Python, one that is cut off has the text up to
/// there. Once there is more than `enough`, the rest stays packed.
fn thawed(packed: &[u8], enough: u64, is_over: &dyn Fn() -> bool) -> (Option<Vec<u8>>, u64) {
    let mut decoder = FrameDecoder::new();
    let whole = unpacked(&mut decoder, packed, enough, is_over);
    // What the decoder still held back when it failed is known only by its blocks.
    (whole, decoder.blocks_decoded() as u64 * LARGEST_BLOCK)
}

fn unpacked(
    decoder: &mut FrameDecoder,
    packed: &[u8],
    enough: u64,
    is_over: &dyn Fn() -> bool,
) -> Option<Vec<u8>> {
    let mut rest = packed;
    decoder.init(&mut rest).ok()?;
    let mut whole = Vec::new();
    let mut is_cut = false;
    while !decoder.is_finished() {
        if is_over() {
            return None;
        }
        match cut_off(rest) {
            Some(last) => {
                is_cut = true;
                decoder.decode_blocks(&last[..], BlockDecodingStrategy::All)
            }
            None => decoder.decode_blocks(&mut rest, BlockDecodingStrategy::UptoBlocks(1)),
        }
        .ok()?;
        decoder.collect_to_writer(&mut whole).ok()?;
        if whole.len() as u64 > LIMITS.thawed_bytes {
            return None;
        }
        if whole.len() as u64 > enough {
            return Some(whole);
        }
    }
    let said = decoder.get_checksum_from_data();
    let is_right = is_cut || said.is_none() || said == decoder.get_calculated_checksum();
    is_right.then_some(whole)
}

/// A last block in place of the one that begins here, when that is not all there. The decoder gives the
/// end of its text only after a last one. Bytes that were stored as they are can be read up to the cut.
fn cut_off(rest: &[u8]) -> Option<Vec<u8>> {
    const STORED: usize = 0;
    const REPEATED: usize = 1;
    let last = |stored: &[u8]| {
        let head = (stored.len() << 3 | 1).to_le_bytes();
        // After it the place of a checksum, which the decoder reads in some files.
        [&head[..3], stored, &[0; 4]].concat()
    };
    let Some((head, body)) = rest.split_first_chunk::<3>() else {
        return Some(last(&[]));
    };
    let head = usize::from(head[0]) | usize::from(head[1]) << 8 | usize::from(head[2]) << 16;
    let (kind, size) = (head >> 1 & 3, head >> 3);
    let needed = if kind == REPEATED { 1 } else { size };
    (body.len() < needed).then(|| last(if kind == STORED { body } else { &[] }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_day_a_time_and_a_tag_name_a_session() {
        assert!(is_session("20260102-030405-0a1b2c"));
        for name in [
            "",
            "20260102-030405-0A1B2C",
            "20260102-030405-0a1b2",
            "20260102-030405-0a1b2c-",
            "2026010-0030405-0a1b2c",
            "../60102-030405-0a1b2c",
        ] {
            assert!(!is_session(name), "{name}");
        }
    }

    #[test]
    fn a_line_that_began_before_the_part_that_is_read_is_left_out() {
        let read = |start| {
            let end = End::new(b"one\ntwo\n\nthree".to_vec(), start);
            let lines = end
                .lines()
                .map(|line| String::from_utf8_lossy(line).into_owned());
            (end.size(), lines.collect::<Vec<_>>())
        };
        assert_eq!(
            read(0),
            (14, vec!["one".into(), "two".into(), "three".into()])
        );
        assert_eq!(read(4), (10, vec!["two".into(), "three".into()]));
        assert_eq!(read(5), (9, vec!["three".into()]));
        assert_eq!(read(11), (3, vec![]));
        assert_eq!(read(14), (0, vec![]));
    }

    #[test]
    fn a_file_that_is_not_compressed_takes_its_size_from_what_is_read() {
        let state = tempfile::tempdir().unwrap();
        let name = "20260102-030405-0a1b2c.jsonl.zst";
        fs::write(state.path().join(name), [0; 1000]).unwrap();
        let kept = Kept::open(state.path()).unwrap();
        let end = kept.end(&kept.sessions[0], LIMITS.bytes, &|| false);
        assert_eq!((end.size(), end.lines().count()), (1000, 0));
    }

    #[test]
    fn nothing_more_is_unpacked_once_it_is_over() {
        // A frame of one block, which holds "a" three times.
        let packed = b"\x28\xb5\x2f\xfd\x00\x38\x1b\x00\x00a";
        let thawed = |is_over| thawed(packed, u64::MAX, &|| is_over);
        assert_eq!(thawed(false).0.unwrap(), b"aaa");
        assert_eq!(thawed(true), (None, 0));
    }

    #[test]
    fn the_rest_stays_packed_once_there_is_enough() {
        // A frame of blocks that each hold one letter as often as a block may.
        let size = usize::try_from(LARGEST_BLOCK).unwrap();
        let block = |last: usize| {
            let head = (size << 3 | 1 << 1 | last).to_le_bytes();
            [head[0], head[1], head[2], b'a']
        };
        let mut packed = b"\x28\xb5\x2f\xfd\x00\x38".to_vec();
        packed.extend([block(0); 63].concat());
        packed.extend(block(1));
        let start = |enough| thawed(&packed, enough, &|| false).0.unwrap().len();
        assert_eq!(start(u64::MAX), 64 * size);
        // The decoder holds back what later blocks may repeat.
        assert!((2 * size..5 * size).contains(&start(LARGEST_BLOCK)));
    }
}
