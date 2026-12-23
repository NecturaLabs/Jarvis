//! `pc_shell`: one command in the user's own words, run once by the shell.
//!
//! It may do whatever the user's own programs may. A systemd scope caps its memory, tasks and time and
//! ends with it, `setpriv` keeps `sudo` from giving it more rights, and it gets no variable of this
//! program's.

use std::{
    ffi::OsString,
    path::{Path, PathBuf},
    time::Duration,
};

use jarvis_system::{
    scope::{Job, Live, Stop},
    until::Until,
};
use serde::Deserialize;

use crate::{
    commands::{Commands, No},
    facts::{SHELL, say_shell},
    limits::{Done, Limits},
    path::real,
};

#[derive(Debug, Deserialize)]
pub struct Asked {
    command: String,
    /// The folder it was bound to start in.
    start: Option<PathBuf>,
    /// Its scope, which the caller can end as well.
    unit: String,
    /// When it must have started. Without it, it is too late.
    #[serde(default)]
    until: Until,
}

#[derive(Debug, Deserialize)]
pub struct Setting {
    home: PathBuf,
    /// Jarvis's own folder, where a command starts while it is there.
    workspace: Option<PathBuf>,
    #[serde(flatten)]
    limits: Limits,
}

/// Where a command starts. The workspace counts only as itself: a link, or a folder behind one, is another.
pub fn start<'a>(home: &'a Path, workspace: Option<&'a PathBuf>) -> &'a Path {
    let itself = |folder: &&PathBuf| {
        folder.symlink_metadata().is_ok_and(|found| found.is_dir()) && real(folder) == **folder
    };
    workspace.filter(itself).map_or(home, PathBuf::as_path)
}

impl Setting {
    fn place(&self) -> &Path {
        start(&self.home, self.workspace.as_ref())
    }

    fn command_line(&self, asked: &Asked, start: &Path) -> Vec<OsString> {
        let programs = &SHELL.programs;
        let mut line = self
            .limits
            .scope(&asked.unit, self.limits.timeout_s, Some(start));
        let mut home = OsString::from("HOME=");
        home.push(&self.home);
        line.extend([
            programs.env.clone().into(),
            "-i".into(),
            format!("PATH={}", SHELL.path).into(),
            home,
            "LANG=C.UTF-8".into(),
            "TERM=dumb".into(),
            programs.sh.clone().into(),
            "-c".into(),
            asked.command.clone().into(),
        ]);
        line
    }
}

/// Runs the command, unless it would start somewhere else than it was bound to.
pub(crate) async fn run(
    commands: &Commands,
    asked: &Asked,
    setting: &Setting,
    stop: Stop,
) -> Result<Done, No> {
    let place = setting.place();
    if asked.start.as_deref().is_some_and(|start| start != place) {
        return Err(No::Said(say_shell("moved", &[])));
    }
    let limits = &setting.limits;
    let job = Job {
        command: setting.command_line(asked, place),
        unit: asked.unit.clone(),
        limit: Duration::from_secs_f64(limits.timeout_s),
        until: Some(asked.until),
        keep: limits.room * 4,
        input: None,
        given: Vec::new(),
        live: Live::default(),
        holds: Box::new(()),
    };
    let ran = commands.run(job, stop).await?;
    let late = say_shell("late", &[("seconds", &limits.seconds())]);
    Ok(limits.told(&ran, &late))
}
