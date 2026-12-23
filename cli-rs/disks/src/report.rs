//! The whole answer in words, for a program that runs where the drives are.

use std::path::{Path, PathBuf};

use crate::{Drive, line, plain, summary};

/// All that the drives say, or why nothing is known. The names of drives and folders in it are other people's
/// words.
pub fn report(drives: &Result<Vec<Drive>, crate::Unknown>, home: Option<&Path>) -> String {
    let drives = match drives {
        Ok(drives) => drives,
        Err(unknown) => return sentence(&[unknown.to_string()]),
    };
    let home = home.and_then(|home| mounted(drives, home));
    let holds = |drive: &Drive| holds(drive, home.as_deref());
    let mut lines = vec![sentence(&summary(drives, |drive| match holds(drive) {
        Some(holds) => format!("the {holds}"),
        None if drive.model.is_empty() => "another drive".to_owned(),
        None => format!("the drive {}", drive.model),
    }))];
    lines.extend(drives.iter().map(|drive| {
        let label = holds(drive).map_or_else(|| place(drive), str::to_owned);
        line(drive, &capital(&label), |degrees| {
            format!("{degrees:.0} °C")
        })
    }));
    lines.join("\n")
}

/// The folder that the user's own files are mounted at, when a drive here has it.
fn mounted(drives: &[Drive], home: &Path) -> Option<PathBuf> {
    let folders = drives.iter().flat_map(|drive| &drive.folders);
    let on = folders.filter(|folder| is_on(home, folder));
    on.max_by_key(|folder| folder.as_os_str().len()).cloned()
}

/// By the device: a file system that is on no drive may be mounted between the two, and macOS shows a folder of
/// one volume in another.
#[cfg(unix)]
fn is_on(home: &Path, folder: &Path) -> bool {
    use std::os::unix::fs::MetadataExt as _;
    let device = |path: &Path| path.metadata().ok().map(|found| found.dev());
    let own = device(home);
    own.is_some() && own == device(folder)
}

#[cfg(not(unix))]
fn is_on(home: &Path, folder: &Path) -> bool {
    home.starts_with(folder)
}

fn is_system(folder: &Path) -> bool {
    folder == system() || cfg!(target_os = "macos") && folder.starts_with("/System/Volumes")
}

fn system() -> PathBuf {
    if !cfg!(windows) {
        return "/".into();
    }
    let mut drive = std::env::var_os("SystemDrive").unwrap_or_else(|| "C:".into());
    drive.push("\\");
    drive.into()
}

/// What the user has on a drive, in our words.
fn holds(drive: &Drive, home: Option<&Path>) -> Option<&'static str> {
    let is_home = drive.folders.iter().any(|folder| home == Some(folder));
    match (
        drive.folders.iter().any(|folder| is_system(folder)),
        is_home,
    ) {
        (true, true) => Some("system and home disk"),
        (true, false) => Some("system disk"),
        (false, true) => Some("home disk"),
        (false, false) => None,
    }
}

/// Another drive by its folder, which tells two of one model apart.
fn place(drive: &Drive) -> String {
    let shortest = drive
        .folders
        .iter()
        .min_by_key(|folder| folder.as_os_str().len());
    // A drive that is plugged in names its folder itself.
    match shortest.map(|folder| plain(&folder.to_string_lossy().replace('\\', "/"))) {
        Some(folder) if !folder.is_empty() => format!("disk {folder}"),
        _ => "drive".to_owned(),
    }
}

fn sentence(parts: &[String]) -> String {
    let joined = match parts {
        [first @ .., last] if !first.is_empty() => format!("{} and {last}", first.join(", ")),
        parts => parts.concat(),
    };
    capital(&joined) + "."
}

fn capital(text: &str) -> String {
    let mut rest = text.chars();
    let first = rest.next().map(char::to_uppercase);
    first.into_iter().flatten().chain(rest).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Health, Unknown};

    fn drive(model: &str, folder: &Path, life_used: u32) -> Drive {
        Drive {
            model: model.into(),
            bytes: 2_000_000_000_000,
            folders: vec![folder.into()],
            health: Some(Health {
                life_used: Some(life_used),
                ..Health::default()
            }),
        }
    }

    #[test]
    fn each_drive_has_a_line_under_the_sum_of_them() {
        let system = system();
        let other = Path::new("/no/such <b>folder");
        let drives = Ok(vec![
            drive("Orbit A", &system, 61),
            drive("Orbit B", other, 3),
        ]);

        let text = report(&drives, Some(&system));

        let lines: Vec<_> = text.lines().collect();
        assert_eq!(
            lines[0],
            "All 2 drives report no problem and the most worn, the system and home disk, has used 61 percent of its life."
        );
        assert!(
            lines[1]
                .starts_with("System and home disk (Orbit A, 2.0 TB): reports no problem, 61% of")
        );
        assert!(
            lines[2].starts_with("Disk /no/such bfolder (Orbit B, 2.0 TB): "),
            "{text}"
        );
        assert!(report(&drives, None).contains("\nSystem disk (Orbit A"));
    }

    #[test]
    fn what_is_not_known_is_said_in_a_sentence() {
        let text = report(&Err(Unknown::NoSource), None);
        assert_eq!(
            text,
            "The health of the drives is not known: Jarvis cannot read it on this system."
        );
        assert_eq!(
            report(&Ok(Vec::new()), None),
            "No drive was found that could tell of its health."
        );
    }
}
