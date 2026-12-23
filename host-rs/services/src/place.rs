//! Where this Jarvis keeps its files and what it is started with.

use std::{
    ffi::OsString,
    fs,
    path::{Path, PathBuf},
    thread,
    time::Duration,
};

use jarvis_settings::{
    Settings,
    folders::{Folders, pure},
    words::strip,
};

use crate::{Refused, contract::CONTRACT};

/// The name of the host's folders. The terminal client has its own.
const APP: &str = "jarvis-host";
/// The folder of the second profile within those of the first (ADR 0043).
const SANDBOX: &str = "sandbox";

/// The folders and programs that units and profiles name. Every path is text, for that is all a
/// unit can hold.
#[derive(Clone, Debug)]
pub struct Place {
    /// Where the user's settings, data and state lie, for every program.
    pub config_home: String,
    pub data_home: String,
    pub state_home: String,
    /// Jarvis's own folder for settings.
    pub config: String,
    /// Jarvis's own folder for what it keeps.
    pub state: String,
    /// The Python of the checkout this belongs to. `jarvisctl` lies beside it.
    pub python: String,
    /// Where programs are looked for, as in `PATH`.
    pub search: OsString,
    /// How many processors the computer has.
    pub processors: usize,
    /// Whether this is the second profile. It shares the model server and never manages it.
    pub sandbox: bool,
    /// Where the kernel says how much memory is free.
    pub meminfo: PathBuf,
    /// Where the kernel says what each unit holds.
    pub cgroups: PathBuf,
    /// How long to wait for another program that changes the mode or restarts the model server.
    pub mode_wait: Duration,
    /// How long to wait for another program that saves settings.
    pub save_wait: Duration,
    pub(crate) folders: Folders,
}

impl Place {
    /// The place of the user with these folders. `None` when a path is no text.
    pub fn new(folders: &Folders, sandbox: bool, python: &Path) -> Option<Self> {
        let text = |path: &Path| path.to_str().map(pure);
        let config_home = text(&folders.config)?;
        let state_home = text(&folders.state)?;
        let own = |home: &str| match sandbox {
            true => pure(&format!("{home}/{APP}/{SANDBOX}")),
            false => pure(&format!("{home}/{APP}")),
        };
        Some(Self {
            config: own(&config_home),
            state: own(&state_home),
            data_home: text(&folders.data)?,
            config_home,
            state_home,
            python: python.to_str()?.to_owned(),
            search: std::env::var_os("PATH").unwrap_or_else(|| "/bin:/usr/bin".into()),
            processors: processors(),
            sandbox,
            meminfo: "/proc/meminfo".into(),
            cgroups: "/sys/fs/cgroup".into(),
            mode_wait: Duration::from_secs(CONTRACT.mode_lock_s),
            save_wait: Duration::from_secs(5),
            folders: folders.clone(),
        })
    }

    /// The place of the profile the user chose. `None` without a home folder, when a path is no text,
    /// and for a sandbox that holds a link: Python leaves that one, and says so.
    pub fn chosen(python: &Path) -> Option<Self> {
        let folders = Folders::of_user()?;
        let live = Self::new(&folders, false, python)?;
        let chosen = fs::read_to_string(format!("{}/profile", live.state));
        if !chosen.is_ok_and(|chosen| strip(&chosen) == SANDBOX) {
            return Some(live);
        }
        let sandbox = Self::new(&folders, true, python)?;
        let own = [&sandbox.config, &sandbox.state];
        let is_apart = own.iter().all(|folder| !holds_a_link(Path::new(folder)));
        is_apart.then_some(sandbox)
    }

    /// Reads the settings as they are now.
    ///
    /// # Errors
    ///
    /// The file cannot be read, or something in it is wrong.
    pub fn settings(&self) -> Result<Settings, Refused> {
        let read = jarvis_settings::load(Path::new(&self.settings_file()), &self.folders);
        read.map_err(|refused| Refused(refused.said))
    }

    /// The first profile's folder for what Jarvis keeps. The second one uses its Spotify login.
    pub fn live_state(&self) -> String {
        format!("{}/{APP}", self.state_home)
    }

    /// The first profile's folder for settings, which holds the second one's.
    pub fn live_config(&self) -> String {
        format!("{}/{APP}", self.config_home)
    }

    pub fn home(&self) -> &Path {
        &self.folders.home
    }

    /// Jarvis's own folders, which no file operation may reach.
    pub fn protected(&self) -> Vec<PathBuf> {
        self.folders.protected()
    }

    pub fn settings_file(&self) -> String {
        format!("{}/config.toml", self.config)
    }

    /// The profile the model server is started with.
    pub fn profile_file(&self) -> String {
        format!("{}/strata-profile.json", self.config)
    }

    /// Where the model server says that it is ready.
    pub fn ready_file(&self) -> String {
        format!("{}/strata-ready.json", self.state)
    }

    pub fn strata_log(&self) -> String {
        format!("{}/strata.log", self.state)
    }

    pub fn unit_folder(&self) -> String {
        format!("{}/systemd/user", self.config_home)
    }

    /// The `jarvisctl` that the units start.
    pub(crate) fn jarvisctl(&self) -> String {
        let folder = Path::new(&self.python).parent();
        let folder = folder.and_then(Path::to_str).unwrap_or_default();
        pure(&format!("{folder}/jarvisctl"))
    }
}

/// How many processors are on, whatever this process itself may use: the profile must not depend
/// on where `jarvisctl` is run from.
fn processors() -> usize {
    let online = fs::read_to_string("/sys/devices/system/cpu/online");
    let counted = online.ok().and_then(|ranges| counted(ranges.trim()));
    counted.unwrap_or_else(|| thread::available_parallelism().map_or(8, Into::into))
}

/// The numbers in a list like `0-3,8`.
fn counted(ranges: &str) -> Option<usize> {
    let count = |range: &str| -> Option<usize> {
        let (first, last) = range.split_once('-').unwrap_or((range, range));
        let (first, last): (usize, usize) = (first.parse().ok()?, last.parse().ok()?);
        Some(last.checked_sub(first)? + 1)
    };
    ranges.split(',').map(count).sum()
}

/// Whether a folder is a link or holds one: what is written through it lands elsewhere, maybe in
/// live's folders. One that cannot be read holds nothing to follow.
fn holds_a_link(folder: &Path) -> bool {
    if folder.is_symlink() {
        return true;
    }
    let mut ahead = vec![folder.to_owned()];
    while let Some(folder) = ahead.pop() {
        for entry in fs::read_dir(folder).into_iter().flatten().flatten() {
            match entry.file_type() {
                Ok(kind) if kind.is_symlink() => return true,
                Ok(kind) if kind.is_dir() => ahead.push(entry.path()),
                _ => {}
            }
        }
    }
    false
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn processors_are_counted_in_ranges() {
        assert_eq!(counted("0-31"), Some(32));
        assert_eq!(counted("0"), Some(1));
        assert_eq!(counted("0-3,8,10-11"), Some(7));
        assert_eq!(counted(""), None);
    }

    #[test]
    fn the_second_profile_has_folders_of_its_own() {
        let folders = Folders {
            home: "/home/a".into(),
            config: "/home/a/.config/".into(),
            state: "/home/a//.local/state".into(),
            data: "/home/a/.local/share".into(),
        };
        let place = |sandbox| Place::new(&folders, sandbox, Path::new("/j/.venv/bin/python"));
        let (live, sandbox) = (place(false).unwrap(), place(true).unwrap());

        assert_eq!(
            live.settings_file(),
            "/home/a/.config/jarvis-host/config.toml"
        );
        assert_eq!(
            sandbox.strata_log(),
            "/home/a/.local/state/jarvis-host/sandbox/strata.log"
        );
        // systemd knows one folder for units, whatever the profile.
        assert_eq!(live.unit_folder(), sandbox.unit_folder());
        assert_eq!(live.jarvisctl(), "/j/.venv/bin/jarvisctl");
    }
}
