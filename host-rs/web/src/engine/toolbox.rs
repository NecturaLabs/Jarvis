//! The sandbox of the program that runs a request's other tools, which is this one (`crate::toolhost`):
//! with the network and the profile's folders, and without a command of the user. Pages are read by a
//! program in Python, so that is there too.

use std::{
    ffi::OsString,
    io,
    path::{Path, PathBuf},
};

use jarvis_local::layout::Place;
use serde::Deserialize;

use super::{
    sandbox::{BWRAP, ISOLATED, Line, TRUST, scope},
    shut::WORKSPACE,
    transcript::PICTURES,
    usrview::{Computer, View},
};
use crate::store::inside::made;

const PROGRAMS: &str = "/jarvis/bin";
/// The Python there, and where its packages lie.
pub const PYTHON: &str = "/jarvis/venv/bin/python";
pub const PACKAGES: &str = "/jarvis/src:/jarvis/packages/jarvis/src";
/// What it sees of the profile, a folder before those in it. Each is mounted by itself, so none can be
/// replaced by a link for this server to follow.
const SEEN: [&str; 8] = [
    "home",
    "data",
    "config",
    "config/jarvis",
    "state",
    "state/jarvis",
    "state/jarvis/checks",
    "state/jarvis/transcripts",
];
/// Where the reader finds what the commands of this chat serve, and those of no other chat.
const SERVED: &str = "/run/apps";
/// The most that a folder in memory may hold.
const IN_MEMORY: &str = "134217728";

/// Where the tools are on this computer, and what they use.
#[derive(Deserialize)]
pub struct Toolbox {
    /// The packages `jarvis_host` and `jarvis`, each in its folder, and what both share.
    pub host: PathBuf,
    pub jarvis: PathBuf,
    pub contracts: PathBuf,
    /// The environment they run in.
    pub python: PathBuf,
    /// `agent-browser`, if it is here.
    pub browser: Option<PathBuf>,
    /// This program.
    pub program: PathBuf,
    pub resolver: PathBuf,
}

impl Toolbox {
    /// The command that starts the tools for a request. `apps` is the folder where the commands of its chat
    /// serve.
    pub fn command(
        &self,
        profile: &Path,
        workspace: &Path,
        apps: &Path,
        timezone: &str,
        computer: &Computer,
        view: &View,
    ) -> io::Result<Vec<OsString>> {
        // The tools see this whole folder. A link that leads elsewhere must not show them another.
        if self.contracts.file_name() != Some("contracts".as_ref()) {
            return Err(io::Error::other("it is not the contracts folder"));
        }
        let seen = SEEN.map(str::to_owned).into_iter();
        let seen: Vec<_> = seen.chain([format!("{}/{PICTURES}", SEEN[7])]).collect();
        for folder in &seen {
            let mut at = made(profile, [])?;
            for part in folder.split('/') {
                at = at.folder(part)?;
            }
        }
        let mut line = Line::default();
        line.add(scope()).add([BWRAP]).add(ISOLATED);
        line.add(["--share-net", "--ro-bind", "/usr", "/usr"]);
        line.add(computer.places().iter().flat_map(Place::options));
        line.add(view.of(computer).iter());
        line.add(["--hostname", "jarvis-profile"]);
        for (from, to) in [
            (&self.host, "/jarvis/src"),
            (&self.jarvis, "/jarvis/packages/jarvis/src"),
            // The package's links into `contracts/` hold where both keep their places.
            (&self.contracts, "/jarvis/contracts"),
            (&self.python, "/jarvis/venv"),
        ] {
            line.mount("--ro-bind", from, to);
        }
        if let Some(browser) = &self.browser {
            line.mount("--ro-bind", browser, &format!("{PROGRAMS}/agent-browser"));
        }
        let program = format!("{PROGRAMS}/jarvis-web");
        line.mount("--ro-bind", &self.program, &program);
        line.mount("--ro-bind-try", &self.resolver, "/etc/resolv.conf");
        for path in TRUST.into_iter().chain(["/etc/fonts", "/etc/localtime"]) {
            line.add(["--ro-bind-try", path, path]);
        }
        line.add(["--proc", "/proc", "--dev", "/dev"]);
        for place in ["/dev/shm", "/tmp"] {
            line.add(["--size", IN_MEMORY, "--tmpfs", place]);
        }
        line.add(["--tmpfs", "/run"]);
        line.mount("--ro-bind-try", apps, SERVED);
        for folder in seen {
            line.mount(
                "--bind",
                &profile.join(&folder),
                &format!("/profile/{folder}"),
            );
        }
        line.mount("--bind", workspace, WORKSPACE);
        line.add(["--chdir", WORKSPACE]);
        let path = match self.browser {
            Some(_) => format!("{PROGRAMS}:/usr/bin"),
            None => "/usr/bin".to_owned(),
        };
        for (name, value) in [
            ("HOME", "/profile/home"),
            ("XDG_CONFIG_HOME", "/profile/config"),
            ("XDG_STATE_HOME", "/profile/state"),
            ("XDG_DATA_HOME", "/profile/data"),
            ("XDG_RUNTIME_DIR", "/run/profile"),
            ("PATH", &path),
            // No sound.
            ("PULSE_SERVER", "unix:/nonexistent"),
            ("PIPEWIRE_REMOTE", "/nonexistent"),
            ("LANG", "C.UTF-8"),
        ] {
            line.add(["--setenv", name, value]);
        }
        if !timezone.is_empty() {
            line.add(["--setenv", "TZ", timezone]); // Their day and time are the user's.
        }
        line.add([&*program, "tools"]);
        Ok(line.0)
    }
}

#[cfg(test)]
mod tests {
    use std::{fs, os::unix::fs::symlink};

    use jarvis_system::{folder::Private, names::text};

    use jarvis_model::stand::cases;

    use super::{
        super::{sandbox::tests::quota, usrview::lay_places},
        *,
    };

    fn toolbox(all: bool) -> Toolbox {
        Toolbox {
            host: "/packages/jarvis-host/src".into(),
            jarvis: "/packages/jarvis/src".into(),
            contracts: "/contracts".into(),
            python: "/venv".into(),
            browser: all.then(|| "/agent-browser".into()),
            program: "/jarvis-web".into(),
            resolver: "/resolv.conf".into(),
        }
    }

    #[test]
    fn the_tools_sandbox_holds_what_they_need() -> anyhow::Result<()> {
        for case in cases("toolbox")? {
            let place = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
            let profile = place.path().join("profile"); // made with its first request
            lay_places(place.path(), "usr/lib")?;
            let computer = Computer {
                usr: place.path().join("usr"),
                records: place.path().join("records"),
                extra: vec![],
                rea: None,
            };
            let view = View::default();
            let toolbox = toolbox(case["all"] == true);
            let (files, apps) = (Path::new("/files"), Path::new("/shared/apps"));
            let command = toolbox.command(&profile, files, apps, "", &computer, &view)?;
            let here = text(place.path().as_os_str());
            let command: Vec<_> = command
                .iter()
                .map(|it| text(it).replace(&here, "").replace(&quota(), "{quota}"))
                .collect();
            assert_eq!(serde_json::json!(command), case["command"]);
            assert!(profile.join("state/jarvis/transcripts/pictures").is_dir());
            let zone = "Asia/Tokyo";
            let there = toolbox.command(&profile, files, apps, zone, &computer, &view)?;
            let there: Vec<_> = there.iter().map(|it| text(it)).collect();
            assert!(there.windows(3).any(|it| it == ["--setenv", "TZ", zone]));
        }
        Ok(())
    }

    #[test]
    fn a_link_in_the_profile_or_another_folder_starts_nothing() -> anyhow::Result<()> {
        let place = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
        let computer = Computer {
            usr: place.path().join("usr"),
            records: place.path().join("records"),
            extra: vec![],
            rea: None,
        };
        let view = View::default();
        let command = |toolbox: &Toolbox| {
            toolbox.command(
                place.path(),
                Path::new("/files"),
                Path::new("/apps"),
                "",
                &computer,
                &view,
            )
        };
        let elsewhere = Toolbox {
            contracts: "/etc".into(),
            ..toolbox(false)
        };
        assert!(command(&elsewhere).is_err());
        assert!(command(&toolbox(false)).is_ok());
        for folder in SEEN.iter().chain([&"state/jarvis/transcripts/pictures"]) {
            let folder = place.path().join(folder);
            let aside = place.path().join("aside");
            fs::rename(&folder, &aside)?;
            symlink(&aside, &folder)?;
            assert!(command(&toolbox(false)).is_err(), "{folder:?}");
            fs::remove_file(&folder)?;
            fs::rename(&aside, &folder)?;
        }
        assert!(command(&toolbox(false)).is_ok());
        Ok(())
    }
}
