//! What others may read of Jarvis's files, whatever the user's umask is. It is one for the whole
//! process, so this test has a program of its own.
#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{fs, os::unix::fs::PermissionsExt as _};

use jarvis_services::files;
use rustix::{fs::Mode, process::umask};

/// The sums beside the programs are such a file: another user's programs compare them too.
#[test]
fn a_file_has_the_rights_it_is_given_under_any_umask() {
    let folder = tempfile::tempdir().unwrap();
    for mask in [0o077, 0o777, 0] {
        umask(Mode::from_bits_retain(mask));
        for mode in [files::OPEN, 0o600] {
            let path = folder.path().join(format!("{mask}-{mode}"));
            files::write(path.to_str().unwrap(), b"x", mode).unwrap();
            let now = fs::metadata(path).unwrap().permissions().mode() & 0o777;
            assert_eq!(now, mode, "{mask:o}");
        }
    }
}
