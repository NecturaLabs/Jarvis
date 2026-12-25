//! Files of a workspace sent to the browser: one as it is, or a folder as a zip. Both are read while
//! they are sent, so that no large file is ever held whole.

use std::{
    collections::HashSet,
    fs::File,
    io::{self, Read as _, Write},
    sync::{Arc, Condvar, Mutex, PoisonError},
    time::Duration,
};

use rustix::fs::{FileType, OFlags, SeekFrom, Stat, fstat, seek};
use zip::{CompressionMethod, DateTime, ZipWriter, write::SimpleFileOptions};

use super::{DEEPEST, Done, OF_THE_SYSTEM, Wrong, kind, open, parts, revision};
use crate::store::inside::Inside;

/// How large a workspace is.
pub const WORKSPACE: i64 = 10_000_000_000;
const MOST_FILES: usize = 100_000;
/// The bytes of names in one zip, which are held until its end.
const LONGEST_NAMES: usize = 16 * 1024 * 1024;
/// The bytes held of the folders that a walk is in, with what each name takes beside its letters.
const LARGEST_LISTS: usize = 2 * LONGEST_NAMES;
const NAME: usize = 48;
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
    /// The bytes of names that are held until it is sent.
    pub names: usize,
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
    /// From the folder that is sent.
    path: String,
    size: i64,
}

/// The accounts whose folder is walked now. A walk may look at every file of a workspace, so there
/// are only a few at once, and one of an account.
#[derive(Default)]
pub struct Walks(Arc<Places>);

#[derive(Default)]
struct Places {
    accounts: Mutex<HashSet<String>>,
    ended: Condvar,
}

/// A walk, or the sending of a large folder, that has its place until this is dropped.
pub struct Walking(Arc<Places>, String);

impl Walks {
    const MOST: usize = 4;

    /// Waits for a place, `None` when there is none after `longest`.
    pub fn begin(&self, account: &str, longest: Duration) -> Option<Walking> {
        let accounts = self
            .0
            .accounts
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        let is_full =
            |accounts: &mut HashSet<_>| accounts.len() >= Self::MOST || accounts.contains(account);
        let waited = self.0.ended.wait_timeout_while(accounts, longest, is_full);
        let (mut accounts, waited) = waited.unwrap_or_else(PoisonError::into_inner);
        if waited.timed_out() {
            return None;
        }
        accounts.insert(account.to_owned());
        Some(Walking(Arc::clone(&self.0), account.to_owned()))
    }
}

impl Drop for Walking {
    fn drop(&mut self) {
        let accounts = self.0.accounts.lock();
        let mut accounts = accounts.unwrap_or_else(PoisonError::into_inner);
        accounts.remove(&self.1);
        self.0.ended.notify_all();
    }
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

/// At most `most` bytes of a file, after a write that was under way when its times were looked at.
///
/// A write sets the times before it changes a byte, so one that began earlier would show neither
/// before nor after the reading. The kernel tells where a file has a hole only between two writes.
fn settled(file: &File, most: u64) -> io::Result<Vec<u8>> {
    let _ = seek(file, SeekFrom::Hole(0)); // an empty file has none
    seek(file, SeekFrom::Start(0))?;
    let mut content = Vec::new();
    file.take(most).read_to_end(&mut content)?;
    Ok(content)
}

/// When a file last changed in any way, in seconds. Nobody can set it.
pub fn changed(root: &Inside, path: &str) -> Done<f64> {
    let (_, info) = regular(root, &owned(&parts(path)?))?;
    Ok(info.st_ctime as f64 + info.st_ctime_nsec as f64 / 1e9)
}

/// The whole of a file of at most `limit` bytes that is still as `expected`, when that is given.
pub fn whole(root: &Inside, path: &str, limit: usize, expected: Option<&str>) -> Done<Vec<u8>> {
    let (file, info) = regular(root, &owned(&parts(path)?))?;
    let most = limit as u64;
    if info.st_size.cast_unsigned() > most {
        return Err(Wrong::TooLarge);
    }
    let content = settled(&file, most + 1)?;
    let is_stale = |expected| {
        let now = fstat(&file).map(|now| revision(&now));
        revision(&info) != expected || now.as_deref() != Ok(expected)
    };
    if expected.is_some_and(is_stale) {
        return Err(Wrong::Stale);
    }
    if content.len() > limit {
        return Err(Wrong::TooLarge);
    }
    Ok(content)
}

/// The whole of a file of at most `limit` bytes that has this one name and nobody changes meanwhile.
pub fn unchanged(root: &Inside, path: &str, limit: usize) -> Done<Vec<u8>> {
    let (file, info) = regular(root, &owned(&parts(path)?))?;
    let most = limit as u64;
    if info.st_nlink != 1 {
        return Err(Wrong::Io);
    }
    if info.st_size.cast_unsigned() > most {
        return Err(Wrong::TooLarge);
    }
    let content = settled(&file, most + 1)?;
    if revision(&fstat(&file)?) != revision(&info) {
        return Err(Wrong::Stale);
    }
    if content.len() > limit {
        return Err(Wrong::TooLarge);
    }
    Ok(content)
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
        names: 0,
        root,
        what: What::File {
            parts,
            revision: revision(&info),
        },
    })
}

impl Download {
    /// The file that is offered, still as it was found.
    pub fn opened(&self) -> Done<File> {
        let What::File {
            parts,
            revision: found,
        } = &self.what
        else {
            return Err(Wrong::Value);
        };
        let (file, info) = regular(&self.root, parts)?;
        if revision(&info) == *found {
            Ok(file)
        } else {
            Err(Wrong::Stale)
        }
    }
}

/// Offers a folder, or the whole workspace. Its files are listed first, so that what the zip holds
/// is known before a byte is sent. That may take a while and some memory: see `Walks`.
pub fn folder(root: Inside, path: &str) -> Done<Download> {
    let above = owned(&parts(path)?);
    let mut walk = Walk::default();
    walk.collect(&open(&root, &above)?, "", 0, above.is_empty())?;
    let Walk { found, names, .. } = walk;
    let content: i64 = found.iter().map(|file| file.size).sum();
    if content > WORKSPACE {
        return Err(Wrong::TooLarge);
    }
    let around = 2 * i64::try_from(names).unwrap_or(WORKSPACE)
        + ENTRY * i64::try_from(found.len()).unwrap_or(WORKSPACE);
    Ok(Download {
        name: format!("{}.zip", above.last().map_or("workspace", String::as_str)),
        size: content + around,
        files: found.len(),
        names,
        root,
        what: What::Folder { above, found },
    })
}

/// The files below a folder. It ends as soon as it would hold too much of them.
#[derive(Default)]
struct Walk {
    found: Vec<Found>,
    /// The bytes of the paths in `found`.
    names: usize,
    /// The bytes held of the folders it is in now.
    lists: usize,
}

impl Walk {
    /// Lists the files below `folder`, whose path is `above`. Links are left out, and names that
    /// another system would take for a path.
    fn collect(&mut self, folder: &Inside, above: &str, depth: usize, is_root: bool) -> Done<()> {
        if depth > DEEPEST {
            return Ok(());
        }
        let before = self.lists;
        let mut names = Vec::new();
        for name in folder.names()? {
            // One that is no Unicode is in no zip.
            if let Ok(name) = String::from_utf8(name?) {
                self.lists += name.len() + NAME;
                if self.lists > LARGEST_LISTS {
                    return Err(Wrong::TooLarge);
                }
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
            let path = || match above {
                "" => name.clone(),
                above => format!("{above}/{name}"),
            };
            match kind(&info) {
                FileType::Directory => {
                    if let Ok(below) = folder.step(&name) {
                        self.collect(&below, &path(), depth + 1, false)?;
                    }
                }
                FileType::RegularFile => {
                    let path = path();
                    let names = self.names + path.len();
                    if self.found.len() >= MOST_FILES || names > LONGEST_NAMES {
                        return Err(Wrong::TooLarge);
                    }
                    self.names = names;
                    self.found.push(Found {
                        path,
                        size: info.st_size,
                    });
                }
                _ => {}
            }
        }
        self.lists = before;
        Ok(())
    }
}

impl Download {
    /// Writes all of it. An error leaves a reply that is cut short, never one that looks whole.
    pub fn send(self, mut out: impl Write) -> io::Result<()> {
        match self.what {
            What::File {
                parts,
                revision: was,
            } => {
                let changed = || io::Error::other("the file changed");
                let (file, info) = regular(&self.root, &parts).map_err(|_| changed())?;
                if revision(&info) != was {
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
                    parts.extend(file.path.split('/').map(str::to_owned));
                    let Ok((content, info)) = regular(&self.root, &parts) else {
                        continue; // deleted or replaced since it was listed
                    };
                    let options = SimpleFileOptions::default()
                        .compression_method(CompressionMethod::Deflated)
                        .last_modified_time(time(info.st_mtime))
                        .unix_permissions(0o644)
                        .large_file(file.size >= LARGE);
                    zip.start_file(file.path, options)?;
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
    use std::{
        os::unix::fs::FileExt as _,
        sync::atomic::{AtomicBool, Ordering},
        thread,
    };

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
    fn a_zip_leaves_out_what_went_and_follows_no_link_put_in_its_place() {
        let place = tempfile::tempdir().unwrap();
        let folder = place.path().join("work");
        std::fs::create_dir(&folder).unwrap();
        let secret = place.path().join("secret.txt");
        std::fs::write(&secret, "secret").unwrap();
        for name in ["a", "b", "c"] {
            std::fs::write(folder.join(name), "kept").unwrap();
        }
        let found = super::folder(Inside::root(&folder).unwrap(), "").unwrap();
        std::fs::remove_file(folder.join("a")).unwrap();
        std::fs::remove_file(folder.join("b")).unwrap();
        std::os::unix::fs::symlink(&secret, folder.join("b")).unwrap();
        std::fs::write(folder.join("c"), "kept, and longer now").unwrap();
        let mut sent = Vec::new();
        found.send(&mut sent).unwrap();
        let mut zip = zip::ZipArchive::new(io::Cursor::new(sent)).unwrap();
        assert_eq!(zip.len(), 1);
        let mut words = String::new();
        zip.by_name("c")
            .unwrap()
            .read_to_string(&mut words)
            .unwrap();
        assert_eq!(words, "kept"); // no more than was counted
    }

    #[test]
    fn a_file_that_changed_before_it_is_sent_is_not_sent() {
        let place = tempfile::tempdir().unwrap();
        std::fs::write(place.path().join("a"), "first").unwrap();
        let found = super::file(Inside::root(place.path()).unwrap(), "a").unwrap();
        std::fs::write(place.path().join("a"), "second").unwrap();
        let mut sent = Vec::new();
        found.send(&mut sent).unwrap_err();
        assert!(sent.is_empty());
    }

    #[test]
    fn a_folder_with_too_many_letters_in_its_names_is_refused_on_the_way() {
        let name = format!("jarvis-web-{}", crate::store::token().unwrap());
        let folder = std::env::temp_dir().join(name);
        std::fs::create_dir(&folder).unwrap();
        // Deeper than a path may be long, so it is made a step at a time.
        let long = "x".repeat(255);
        let mut below = Inside::root(&folder).unwrap();
        for _ in 0..16 {
            below = below.folder(&long).unwrap();
        }
        let (each, all) = (16 * 256 + 255, 5000);
        for at in 0..all {
            let flags = OFlags::WRONLY | OFlags::CREATE;
            let mode = rustix::fs::Mode::RUSR | rustix::fs::Mode::WUSR;
            below.file_with(&format!("{at:0255}"), flags, mode).unwrap();
        }
        let mut walk = Walk::default();
        let ended = walk.collect(&Inside::root(&folder).unwrap(), "", 0, true);
        std::fs::remove_dir_all(folder).unwrap();
        assert_eq!(ended.err(), Some(Wrong::TooLarge));
        assert_eq!(walk.found.len(), LONGEST_NAMES / each);
        assert!(walk.found.len() < all);
    }

    #[test]
    fn few_folders_are_walked_at_once_and_one_of_an_account() {
        let walks = Walks::default();
        let soon = Duration::from_millis(20);
        let first = walks.begin("one", soon).unwrap();
        assert!(walks.begin("one", soon).is_none());
        let more: Vec<_> = ["two", "three", "four"]
            .map(|who| walks.begin(who, soon))
            .into();
        assert!(more.iter().all(Option::is_some));
        assert!(walks.begin("five", soon).is_none());
        std::thread::scope(|threads| {
            let next = threads.spawn(|| walks.begin("one", Duration::from_secs(60)).is_some());
            drop(first);
            assert!(next.join().unwrap());
        });
        assert!(walks.begin("five", soon).is_some());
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

    #[test]
    fn a_file_is_never_read_with_half_of_a_write() {
        const SIZE: usize = 1 << 20;
        let name = format!("jarvis-web-{}", crate::store::token().unwrap());
        let folder = std::env::temp_dir().join(name);
        std::fs::create_dir(&folder).unwrap();
        std::fs::write(folder.join("page"), vec![b'a'; SIZE]).unwrap();
        let root = Inside::root(&folder).unwrap();
        let written = File::options()
            .write(true)
            .open(folder.join("page"))
            .unwrap();
        let is_over = AtomicBool::new(false);
        let mut whole = 0;
        thread::scope(|scope| {
            scope.spawn(|| {
                for page in [vec![b'b'; SIZE], vec![b'a'; SIZE]].iter().cycle() {
                    if is_over.load(Ordering::Relaxed) {
                        break;
                    }
                    written.write_all_at(page, 0).unwrap();
                    thread::sleep(Duration::from_micros(500));
                }
            });
            let read = (0..4000).filter_map(|_| unchanged(&root, "page", SIZE).ok());
            let is_mixed =
                |page: Vec<u8>| page.iter().step_by(4096).any(|letter| *letter != page[0]);
            let mixed = read
                .inspect(|_| whole += 1)
                .filter_map(|page| is_mixed(page).then_some(()));
            let mixed = mixed.count();
            is_over.store(true, Ordering::Relaxed);
            assert_eq!(mixed, 0);
        });
        std::fs::remove_dir_all(&folder).unwrap();
        assert!(whole > 0);
    }
}
