//! Files of a workspace sent to the browser: one as it is, or a folder as a zip. Both are read while
//! they are sent, so that no large file is ever held whole.

use std::{
    fs::File,
    io::{self, Read as _, Write},
};

use rustix::fs::{FileType, OFlags, Stat, fstat};
use zip::{CompressionMethod, DateTime, ZipWriter, write::SimpleFileOptions};

use super::{DEEPEST, Done, OF_THE_SYSTEM, Wrong, kind, open, parts, revision};
use crate::store::inside::Inside;

/// How large a workspace is.
pub const WORKSPACE: i64 = 10_000_000_000;
const MOST_FILES: usize = 100_000;
/// The bytes of names in one zip, which are held until its end.
const LONGEST_NAMES: usize = 16 * 1024 * 1024;
/// What a file adds to a zip beside its content and its name, twice.
const ENTRY: i64 = 150;
/// A file from this size on may not fit a plain entry.
const LARGE: i64 = 1 << 30;
pub const PIECE: usize = 256 * 1024;

/// What is sent once it may be: its name, and the bytes and files that are read for it.
pub struct Download {
    pub name: String,
    pub size: i64,
    pub files: usize,
    root: Inside,
    what: What,
}

enum What {
    File {
        parts: Vec<String>,
        revision: String,
    },
    Folder {
        above: Vec<String>,
        found: Vec<Found>,
    },
}

struct Found {
    parts: Vec<String>,
    size: i64,
}

fn regular(root: &Inside, parts: &[String]) -> Done<(File, Stat)> {
    let (name, above) = parts.split_last().ok_or(Wrong::Value)?;
    let file = open(root, above)?.file(name, OFlags::RDONLY)?;
    let info = fstat(&file)?;
    if kind(&info) != FileType::RegularFile {
        return Err(Wrong::Io);
    }
    Ok((file, info))
}

fn owned(parts: &[&str]) -> Vec<String> {
    parts.iter().map(|part| (*part).to_owned()).collect()
}

/// Offers one file.
pub fn file(root: Inside, path: &str) -> Done<Download> {
    let parts = owned(&parts(path)?);
    let name = parts.last().ok_or(Wrong::Value)?.clone();
    let (_, info) = regular(&root, &parts)?;
    if info.st_size > WORKSPACE {
        return Err(Wrong::TooLarge);
    }
    Ok(Download {
        name,
        size: info.st_size,
        files: 1,
        root,
        what: What::File {
            parts,
            revision: revision(&info),
        },
    })
}

/// Offers a folder, or the whole workspace. Its files are listed first, so that what the zip holds
/// is known before a byte is sent.
pub fn folder(root: Inside, path: &str) -> Done<Download> {
    let above = owned(&parts(path)?);
    let mut found = Vec::new();
    collect(
        &open(&root, &above)?,
        &mut Vec::new(),
        &mut found,
        above.is_empty(),
    )?;
    let content: i64 = found.iter().map(|file| file.size).sum();
    let names: usize = found.iter().map(|file| file.parts.join("/").len()).sum();
    if content > WORKSPACE || names > LONGEST_NAMES {
        return Err(Wrong::TooLarge);
    }
    let around = 2 * i64::try_from(names).unwrap_or(WORKSPACE)
        + ENTRY * i64::try_from(found.len()).unwrap_or(WORKSPACE);
    Ok(Download {
        name: format!("{}.zip", above.last().map_or("workspace", String::as_str)),
        size: content + around,
        files: found.len(),
        root,
        what: What::Folder { above, found },
    })
}

/// Lists the files below a folder. Links are left out, and names that another system would take for
/// a path.
fn collect(
    folder: &Inside,
    parts: &mut Vec<String>,
    found: &mut Vec<Found>,
    is_root: bool,
) -> Done<()> {
    if parts.len() > DEEPEST {
        return Ok(());
    }
    let mut names = Vec::new();
    for name in folder.names()? {
        // One that is no Unicode is in no zip.
        if let Ok(name) = String::from_utf8(name?) {
            names.push(name);
        }
    }
    names.sort_unstable();
    for name in names {
        if (is_root && OF_THE_SYSTEM.contains(&name.as_str())) || name.contains(['\\', ':']) {
            continue;
        }
        let Ok(info) = folder.info(&name) else {
            continue;
        };
        match kind(&info) {
            FileType::Directory => {
                if let Ok(below) = folder.step(&name) {
                    parts.push(name);
                    collect(&below, parts, found, false)?;
                    parts.pop();
                }
            }
            FileType::RegularFile => {
                if found.len() >= MOST_FILES {
                    return Err(Wrong::TooLarge);
                }
                let mut parts = parts.clone();
                parts.push(name);
                found.push(Found {
                    parts,
                    size: info.st_size,
                });
            }
            _ => {}
        }
    }
    Ok(())
}

impl Download {
    /// Writes all of it. An error leaves a reply that is cut short, never one that looks whole.
    pub fn send(self, mut out: impl Write) -> io::Result<()> {
        match &self.what {
            What::File {
                parts,
                revision: was,
            } => {
                let changed = || io::Error::other("the file changed");
                let (file, info) = regular(&self.root, parts).map_err(|_| changed())?;
                if revision(&info) != *was {
                    return Err(changed());
                }
                if copy(&file, info.st_size, &mut out)? < info.st_size {
                    return Err(changed());
                }
                Ok(())
            }
            What::Folder { above, found } => {
                let mut zip = ZipWriter::new_stream(UntilItBreaks { out, broke: false });
                for file in found {
                    let mut parts = above.clone();
                    parts.extend_from_slice(&file.parts);
                    let Ok((content, info)) = regular(&self.root, &parts) else {
                        continue; // deleted or replaced since it was listed
                    };
                    let options = SimpleFileOptions::default()
                        .compression_method(CompressionMethod::Deflated)
                        .last_modified_time(time(info.st_mtime))
                        .unix_permissions(0o644)
                        .large_file(file.size >= LARGE);
                    zip.start_file(file.parts.join("/"), options)?;
                    copy(&content, file.size, &mut zip)?;
                }
                zip.finish()?.into_inner().flush()
            }
        }
    }
}

/// A way out that takes everything once it broke. The archive writes its end when it is dropped, and
/// would say on the standard error that it could not.
struct UntilItBreaks<W> {
    out: W,
    broke: bool,
}

impl<W: Write> Write for UntilItBreaks<W> {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        if self.broke {
            return Ok(bytes.len());
        }
        let written = self.out.write(bytes);
        self.broke = written.is_err();
        written
    }

    fn flush(&mut self) -> io::Result<()> {
        self.out.flush()
    }
}

/// Copies at most `size` bytes, what a file that grows had when it was listed. Returns how many.
fn copy(from: &File, size: i64, to: &mut impl Write) -> io::Result<i64> {
    let mut copied = 0;
    let mut from = from.take(size.try_into().unwrap_or_default());
    let mut piece = vec![0; PIECE];
    loop {
        let read = from.read(&mut piece)?;
        if read == 0 {
            return Ok(copied);
        }
        to.write_all(&piece[..read])?;
        copied += i64::try_from(read).unwrap_or_default();
    }
}

/// When a file was changed, held to the years that a zip can name.
fn time(seconds: i64) -> DateTime {
    let first = DateTime::default();
    let day = seconds.div_euclid(86_400);
    let within = seconds.rem_euclid(86_400);
    // Days to a date of our calendar, counted from March so that a leap day ends its year.
    let from_march = day + 719_468;
    let era = from_march.div_euclid(146_097);
    let of_era = from_march.rem_euclid(146_097);
    let year_of_era = (of_era - of_era / 1460 + of_era / 36_524 - of_era / 146_096) / 365;
    let of_year = of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let from_march = (5 * of_year + 2) / 153;
    let date = of_year - (153 * from_march + 2) / 5 + 1;
    let month = if from_march < 10 {
        from_march + 3
    } else {
        from_march - 9
    };
    let year = year_of_era + era * 400 + i64::from(month <= 2);
    if year < 1980 {
        return first;
    }
    let small = |number: i64| u8::try_from(number).unwrap_or_default();
    let (hour, minute, second) = (within / 3600, within % 3600 / 60, within % 60);
    let made = match u16::try_from(year) {
        Ok(year @ ..=2107) => DateTime::from_date_and_time(
            year,
            small(month),
            small(date),
            small(hour),
            small(minute),
            small(second),
        ),
        _ => DateTime::from_date_and_time(2107, 12, 31, 23, 59, 58),
    };
    made.unwrap_or(first)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn nothing_more_is_written_once_the_reader_left() {
        struct Leaves<'a>(&'a mut Vec<bool>);
        impl Write for Leaves<'_> {
            fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
                let has_left = !self.0.is_empty();
                self.0.push(has_left);
                if has_left {
                    return Err(io::ErrorKind::BrokenPipe.into());
                }
                Ok(bytes.len())
            }

            fn flush(&mut self) -> io::Result<()> {
                Ok(())
            }
        }
        let name = format!("jarvis-web-{}", crate::store::token().unwrap());
        let folder = std::env::temp_dir().join(name);
        std::fs::create_dir(&folder).unwrap();
        for name in ["one", "two"] {
            std::fs::write(folder.join(name), "words").unwrap();
        }
        let found = super::folder(Inside::root(&folder).unwrap(), "").unwrap();
        let mut writes = Vec::new();
        found.send(Leaves(&mut writes)).unwrap_err();
        assert_eq!(writes, [false, true]);
        std::fs::remove_dir_all(folder).unwrap();
    }

    #[test]
    fn a_time_is_a_date_and_held_to_the_years_of_a_zip() {
        for (seconds, said) in [
            (0, (1980, 1, 1, 0, 0, 0)),
            (-5, (1980, 1, 1, 0, 0, 0)),
            (951_827_696, (2000, 2, 29, 12, 34, 56)),
            (1_798_761_598, (2026, 12, 31, 23, 59, 58)),
            (4_354_819_200, (2107, 12, 31, 23, 59, 58)),
            (i64::MAX / 2, (2107, 12, 31, 23, 59, 58)),
        ] {
            let time = time(seconds);
            let date = (time.year(), time.month(), time.day());
            let clock = (time.hour(), time.minute(), time.second());
            assert_eq!(
                (date, clock),
                ((said.0, said.1, said.2), (said.3, said.4, said.5))
            );
        }
    }
}
