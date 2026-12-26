//! What is in an archive. Of each file in it only the start is unpacked, but for an archive in the archive.

use std::{
    collections::BTreeMap,
    io::{self, Cursor, Read, Seek, SeekFrom},
    time::Instant,
};

use flate2::{Compression, read::MultiGzDecoder, write::GzEncoder};
use tar::EntryType;
use zip::{ZipArchive, ZipWriter, result::ZipError};

use crate::{
    Refusal,
    magic::{self, HEAD, Is},
    refused,
};

/// More files than any project has with all that it needs.
const MOST_FILES: usize = 200_000;
/// How large an archive in an archive may be: it is unpacked whole.
const LARGEST_INSIDE: u64 = 64 * 1024 * 1024;
/// How much a packed tape archive may unpack to.
const LARGEST_TAPE: u64 = 4 * 1024 * 1024 * 1024;
/// The name of a longer name may be this long.
const LONGEST_NAME: u64 = 16 * 1024;
const BLOCK: u64 = 512;

/// What an archive holds that does not pass.
#[derive(Debug)]
pub struct Found {
    is: Is,
    /// By the number of its entry.
    pub out: BTreeMap<usize, String>,
    /// Without its programs it is still what it was.
    pub can_lose: bool,
}

impl Found {
    fn new(is: Is) -> Self {
        Self {
            is,
            out: BTreeMap::new(),
            can_lose: true,
        }
    }

    pub fn names(&self) -> Vec<String> {
        self.out.values().cloned().collect()
    }
}

fn damaged(_: impl std::error::Error) -> Refusal {
    Refusal::Damaged
}

fn still(ends: Instant) -> Result<(), Refusal> {
    if Instant::now() < ends {
        Ok(())
    } else {
        Err(Refusal::TooMuch)
    }
}

/// Looks into a file of the kind `is`, which lies `deep` archives deep.
pub fn seen(
    name: &str,
    is: Is,
    file: &mut (impl Read + Seek),
    deep: usize,
    ends: Instant,
) -> Result<Found, Refusal> {
    file.seek(SeekFrom::Start(0)).map_err(damaged)?;
    match is {
        Is::Zip => zip(file, deep, ends),
        Is::Tar => tape(&mut *file, Is::Tar, deep, ends),
        Is::Gzip => {
            let mut head = Vec::new();
            let unpacked = MultiGzDecoder::new(&mut *file).take(HEAD as u64);
            { unpacked }.read_to_end(&mut head).map_err(damaged)?;
            let inner = name.strip_suffix(".gz").unwrap_or(name);
            match magic::head(inner, &head) {
                Is::Tar => {
                    file.seek(SeekFrom::Start(0)).map_err(damaged)?;
                    let unpacked = MultiGzDecoder::new(file).take(LARGEST_TAPE);
                    tape(unpacked, Is::Gzip, deep, ends)
                }
                Is::Data => Ok(Found::new(is)),
                Is::Zip | Is::Gzip => Err(Refusal::Shut("packed")),
                other => Err(refused(other).unwrap_or(Refusal::Damaged)),
            }
        }
        _ => Ok(Found::new(is)),
    }
}

/// Whether an entry of an archive does not pass.
fn is_out(name: &str, mut entry: impl Read, deep: usize, ends: Instant) -> Result<bool, Refusal> {
    let mut start = Vec::new();
    let read = entry.by_ref().take(HEAD as u64).read_to_end(&mut start);
    read.map_err(damaged)?;
    let is = match magic::head(name, &start) {
        // The rest of an old document says what it is.
        Is::Data if !start.starts_with(magic::OLE) => return Ok(false),
        is => is,
    };
    if refused(is).is_some() || deep > 0 {
        return Ok(true);
    }
    let left = LARGEST_INSIDE - start.len() as u64;
    let more = entry.take(left + 1).read_to_end(&mut start);
    if more.map_err(damaged)? as u64 > left {
        return Ok(true);
    }
    let mut inside = Cursor::new(start);
    let is = magic::whole(name, &mut inside).map_err(damaged)?;
    if refused(is).is_some() {
        return Ok(true);
    }
    match seen(name, is, &mut inside, deep + 1, ends) {
        Ok(found) => Ok(!found.out.is_empty()),
        Err(Refusal::TooMuch) => Err(Refusal::TooMuch),
        Err(_) => Ok(true),
    }
}

/// What a zip is by the names in it.
fn package(names: &[&str]) -> Option<Refusal> {
    let has = |name: &str| names.contains(&name);
    if has("AndroidManifest.xml") && names.iter().any(|name| name.ends_with(".dex")) {
        return Some(Refusal::Program("android"));
    }
    let is_ios = |name: &&str| name.starts_with("Payload/") && name.contains(".app/");
    if names.iter().any(is_ios) {
        return Some(Refusal::Program("ios"));
    }
    if has("AppxManifest.xml") || has("AppxMetadata/AppxBundleManifest.xml") {
        return Some(Refusal::Program("package"));
    }
    let is_macro = |name: &&str| {
        name.to_ascii_lowercase().ends_with("vbaproject.bin") || *name == "Basic/script-lc.xml"
    };
    names.iter().any(is_macro).then_some(Refusal::Macros)
}

fn zip(file: &mut (impl Read + Seek), deep: usize, ends: Instant) -> Result<Found, Refusal> {
    let mut files = ZipArchive::new(file).map_err(damaged)?;
    if files.len() > MOST_FILES {
        return Err(Refusal::TooMuch);
    }
    let names: Vec<_> = files.file_names().flatten().collect(); // one that cannot be read is data
    let names: Vec<&str> = names.iter().map(AsRef::as_ref).collect();
    if let Some(refusal) = package(&names) {
        return Err(refusal);
    }
    let mut found = Found::new(Is::Zip);
    // A document would not open any more, and what stands before the archive would be lost.
    let is_document = names.contains(&"[Content_Types].xml") || names.contains(&"mimetype");
    found.can_lose = !is_document && files.offset() == 0;
    for at in 0..files.len() {
        still(ends)?;
        let raw = files.by_index_raw(at).map_err(damaged)?;
        if raw.encrypted() {
            return Err(Refusal::Locked);
        }
        if raw.is_dir() {
            continue; // A link is looked at, too: who unpacks it may write what stands there as a file.
        }
        let name = String::from_utf8_lossy(raw.name_raw()).into_owned();
        drop(raw);
        let entry = match files.by_index(at) {
            Ok(entry) => entry,
            Err(ZipError::UnsupportedArchive(_)) => return Err(Refusal::Shut("packed")),
            Err(_) => return Err(Refusal::Damaged),
        };
        if is_out(&name, entry, deep, ends)? {
            found.out.insert(at, name);
        }
    }
    Ok(found)
}

/// Looks through a tape archive as its blocks are, with the entries that only name the next one.
fn tape(file: impl Read, is: Is, deep: usize, ends: Instant) -> Result<Found, Refusal> {
    let mut found = Found::new(is);
    let mut files = tar::Archive::new(file);
    let mut longer = None;
    for (at, entry) in files.entries().map_err(damaged)?.raw(true).enumerate() {
        still(ends)?;
        if at >= MOST_FILES {
            return Err(Refusal::TooMuch);
        }
        let mut entry = entry.map_err(damaged)?;
        let kind = entry.header().entry_type();
        if names_next(kind) {
            let mut words = Vec::new();
            let read = entry.take(LONGEST_NAME).read_to_end(&mut words);
            read.map_err(damaged)?;
            longer = longer_name(kind, &words).or(longer);
            continue;
        }
        let short = || String::from_utf8_lossy(&entry.path_bytes()).into_owned();
        let name = longer.take().unwrap_or_else(short);
        let holds = kind.is_file() || kind.is_contiguous() || kind.is_gnu_sparse();
        if holds && is_out(&name, &mut entry, deep, ends)? {
            found.out.insert(at, name);
        }
    }
    Ok(found)
}

/// Whether an entry only says something of the next one.
fn names_next(kind: EntryType) -> bool {
    kind.is_gnu_longname() || kind.is_gnu_longlink() || kind.is_pax_local_extensions()
}

/// The name that an entry gives the next one.
fn longer_name(kind: EntryType, words: &[u8]) -> Option<String> {
    let words = String::from_utf8_lossy(words);
    if kind.is_gnu_longname() {
        return Some(words.trim_end_matches('\0').to_owned());
    }
    let mut lines = words.lines().filter_map(|line| line.split_once(' '));
    lines.find_map(|(_, said)| said.strip_prefix("path=").map(str::to_owned))
}

/// The archive without what does not pass.
pub fn without(bytes: &[u8], found: &Found, ends: Instant) -> Result<Vec<u8>, Refusal> {
    match found.is {
        Is::Zip => {
            let mut files = ZipArchive::new(Cursor::new(bytes)).map_err(damaged)?;
            let mut anew = ZipWriter::new(Cursor::new(Vec::with_capacity(bytes.len())));
            anew.set_raw_comment(files.comment().into())
                .map_err(damaged)?;
            for at in (0..files.len()).filter(|at| !found.out.contains_key(at)) {
                still(ends)?;
                let file = files.by_index_raw(at).map_err(damaged)?;
                anew.raw_copy_file(file).map_err(damaged)?;
            }
            Ok(anew.finish().map_err(damaged)?.into_inner())
        }
        Is::Gzip => {
            let mut anew = GzEncoder::new(Vec::new(), Compression::default());
            copy(MultiGzDecoder::new(bytes), found, &mut anew, ends)?;
            anew.finish().map_err(damaged)
        }
        _ => {
            let mut anew = Vec::with_capacity(bytes.len());
            copy(bytes, found, &mut anew, ends)?;
            Ok(anew)
        }
    }
}

/// Copies a tape archive block by block. An entry that only names one that is left out goes with it.
fn copy(
    from: impl Read,
    found: &Found,
    to: &mut impl io::Write,
    ends: Instant,
) -> Result<(), Refusal> {
    let mut files = tar::Archive::new(from);
    let mut named = Vec::new();
    for (at, entry) in files.entries().map_err(damaged)?.raw(true).enumerate() {
        still(ends)?;
        let mut entry = entry.map_err(damaged)?;
        let is_name = names_next(entry.header().entry_type());
        if found.out.contains_key(&at) {
            named.clear();
            continue;
        }
        let mut write = |to: &mut dyn io::Write| -> io::Result<()> {
            to.write_all(entry.header().as_bytes())?;
            let written = io::copy(&mut entry, to)?;
            let rest = written.next_multiple_of(BLOCK) - written;
            io::copy(&mut io::repeat(0).take(rest), to).map(drop)
        };
        if is_name {
            write(&mut named).map_err(damaged)?;
        } else {
            to.write_all(&named).map_err(damaged)?;
            named.clear();
            write(to).map_err(damaged)?;
        }
    }
    let mut end = io::repeat(0).take(2 * BLOCK);
    io::copy(&mut end, to).map(drop).map_err(damaged)
}
