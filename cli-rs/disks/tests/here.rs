//! What the computer that runs the tests says. Nothing of it is printed: it is somebody's own.

use std::{
    path::Path,
    time::{Duration, Instant},
};

use jarvis_disks::{Unknown, read, report};

/// More than any answer takes, and more than a drive that hangs is given.
const TIME: Duration = Duration::from_secs(20);

#[test]
fn this_computer_answers_in_time_without_more_rights() {
    let began = Instant::now();
    let drives = read(TIME);
    assert!(began.elapsed() < TIME + Duration::from_secs(5));
    assert!(!report(&drives, std::env::home_dir().as_deref()).is_empty());

    let told = match drives {
        Ok(drives) => drives,
        Err(unknown) => {
            // Many a Linux has no UDisks. The others bring all that is asked.
            assert!(
                cfg!(target_os = "linux") && unknown != Unknown::NoSource,
                "{unknown:?}"
            );
            return;
        }
    };
    if cfg!(target_os = "linux") {
        return;
    }
    let system = Path::new(if cfg!(windows) { "C:\\" } else { "/" });
    let holds = told
        .iter()
        .filter(|drive| drive.folders.iter().any(|folder| folder == system));
    let sizes: Vec<_> = holds.map(|drive| drive.bytes > 1_000_000_000).collect();
    assert!(
        !sizes.is_empty() && !sizes.contains(&false),
        "{sizes:?} of {}",
        told.len()
    );
}
