//! What the owner of a site switches with a file. It is looked at for each request, so a switch needs
//! no restart and stays through one.

use std::{
    fs::{self, OpenOptions},
    io::{self, ErrorKind},
    os::unix::fs::OpenOptionsExt as _,
    path::Path,
};

use jarvis_system::file::read_written;
use serde_json::{Map, Value};

/// The largest file with a choice that is read.
const LARGEST_CHOICE: u64 = 64 * 1024;

/// Whether a site is closed for maintenance to all but its owners. `file` is there while it is, whatever
/// it is, and one that cannot be looked for keeps the site closed.
pub fn is_closed(file: &Path) -> bool {
    !matches!(fs::symlink_metadata(file), Err(why) if why.kind() == ErrorKind::NotFound)
}

/// Closes a site, or opens it again.
pub fn close(file: &Path, closed: bool) -> io::Result<()> {
    if is_closed(file) == closed {
        return Ok(());
    }
    if closed {
        let mut mark = OpenOptions::new();
        mark.write(true).create(true).truncate(false).mode(0o600);
        return mark.open(file).map(drop);
    }
    match fs::remove_file(file) {
        Err(error) if error.kind() != ErrorKind::NotFound => Err(error),
        _ => Ok(()),
    }
}

/// Which web filters the owner switched, for `jarvis_filter`, which knows what a switch changes. A
/// file that cannot be read chose nothing.
pub fn chosen(file: &Path) -> Map<String, Value> {
    let chosen = read_written(file, LARGEST_CHOICE);
    let chosen = chosen.and_then(|chosen| serde_json::from_slice(&chosen).ok());
    chosen.unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::symlink;

    use jarvis_records::bytes::token;

    use super::*;

    #[test]
    fn a_site_is_open_only_where_there_is_no_mark() {
        let folder = std::env::temp_dir().join(format!("jarvis-site-{}", token().unwrap()));
        fs::create_dir(&folder).unwrap();
        let mark = folder.join("maintenance");
        assert!(!is_closed(&mark));
        close(&mark, true).unwrap();
        assert!(is_closed(&mark));
        // It cannot be looked for.
        assert!(is_closed(&mark.join("in a file")));
        close(&mark, false).unwrap();
        // It leads nowhere, or to itself.
        for target in ["gone/else", "maintenance"] {
            symlink(target, &mark).unwrap();
            assert!(is_closed(&mark), "{target}");
            close(&mark, false).unwrap();
            assert!(!is_closed(&mark), "{target}");
        }
        fs::remove_dir(&folder).unwrap();
    }
}
