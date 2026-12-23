//! `run_command`: one command in a project's folder, run once in a sandbox.
//!
//! The command can write in that folder alone, sees nothing else of the user's, and reaches no service
//! on this PC. A systemd scope caps its memory, tasks and time and ends with it.

use std::{ffi::OsString, path::PathBuf, time::Duration};

use jarvis_program::{log::Level, request};
use jarvis_system::{
    file::{is_swapped, open_folder},
    scope::{Job, Live, Stop},
    until::Until,
};
use rustix::io::Errno;
use serde::Deserialize;
use tokio::task::spawn_blocking;

use crate::{
    background::{self, New, free_port},
    boundary::Boundary,
    commands::{Commands, No, not_started},
    facts::{CODING, SHELL, say_coding},
    limits::{Done, Limits},
    sandbox::Mounts,
};

#[derive(Debug, Deserialize)]
pub struct Bind {
    folder: String,
}

#[derive(Debug, Deserialize)]
pub struct Asked {
    command: String,
    /// The folder it was bound to.
    folder: String,
    /// Its scope, which the caller can end as well.
    unit: String,
    /// When it must have started. Without it, it is too late.
    #[serde(default)]
    until: Until,
}

#[derive(Debug, Deserialize)]
pub struct Setting {
    boundary: Boundary,
    /// Folders of programs that a command finds beside the system's.
    tools: Vec<PathBuf>,
    /// Who makes the commits of a command.
    author: String,
    bwrap: String,
    /// How long a command may go on in the background, and how many at once.
    background_max_s: f64,
    max_background: usize,
    #[serde(flatten)]
    limits: Limits,
}

/// A command that is to go on in the background.
#[derive(Debug, Deserialize)]
pub struct Start {
    #[serde(flatten)]
    asked: Asked,
    id: String,
    whose: String,
}

impl Setting {
    /// The folder of a project that a command may write in, its links followed.
    fn folder(&self, asked: &str) -> Result<PathBuf, No> {
        let folder = self.boundary.writable(asked).map_err(|failed| {
            let folder = self.boundary.readable(asked, true);
            if folder.is_ok_and(|folder| self.boundary.write_roots.contains(&folder)) {
                No::Said(say_coding("write_root", &[]))
            } else {
                No::Folder(failed)
            }
        })?;
        if !folder.is_dir() {
            return Err(No::Said(say_coding("not_folder", &[])));
        }
        Ok(folder)
    }

    /// With a `port` it is a command for the background, which is told to listen there.
    fn job(&self, asked: Asked, port: Option<u16>) -> Result<Job, No> {
        let (time_s, keep) = if port.is_some() {
            (self.background_max_s, CODING.background.kept_bytes)
        } else {
            (self.limits.timeout_s, self.limits.room * 4)
        };
        let changed = || No::Said(say_coding("changed", &[]));
        let folder = self.folder(&asked.folder)?;
        if folder.as_os_str() != &*asked.folder {
            return Err(changed());
        }
        let failed = |error: Errno| not_started(&format!("{:?}", error.kind()));
        let open = open_folder(&folder).map_err(|error| {
            if error == Errno::NOENT || is_swapped(error) {
                changed()
            } else {
                failed(error)
            }
        })?;
        let mut project = Mounts::default();
        project.project(open, &folder).map_err(failed)?;
        let mut tools = Mounts::default();
        let shown = tools.tools(&self.tools, &self.boundary, left_out);
        let shown = shown.map_err(failed)?;
        let mut line = self.limits.scope(&asked.unit, time_s, None);
        line.extend(CODING.fence.held.iter().map(OsString::from));
        line.push(self.bwrap.clone().into());
        line.extend(CODING.sandbox.iter().map(OsString::from));
        for (name, value) in self.environment(&shown, port) {
            line.extend(["--setenv".into(), name.into(), value]);
        }
        line.extend(CODING.system.iter().flatten().map(OsString::from));
        line.append(&mut tools.options);
        line.extend(["--dir".into(), CODING.home.clone().into()]);
        line.append(&mut project.options);
        line.extend(["--chdir".into(), folder.into(), "--".into()]);
        let fence = &CODING.fence;
        let ports: Vec<_> = fence.ports.iter().map(u16::to_string).collect();
        let script = fence.script.iter().map(|line| format!("{line}\n"));
        line.extend([&fence.python, "-I", "-S", "-c"].map(OsString::from));
        line.extend([
            script.collect::<String>().into(),
            fence.landlock.to_string().into(),
            ports.join(",").into(),
            asked.command.into(),
        ]);
        let mut given = tools.given;
        given.append(&mut project.given);
        Ok(Job {
            command: line,
            unit: asked.unit,
            limit: Duration::from_secs_f64(time_s),
            until: Some(asked.until),
            keep,
            input: None,
            given,
            live: Live::default(),
            holds: Box::new(()),
        })
    }

    fn environment(&self, tools: &[PathBuf], port: Option<u16>) -> Vec<(&str, OsString)> {
        let mut path = OsString::new();
        for tool in tools {
            path.push(tool);
            path.push(":");
        }
        path.push(&SHELL.path);
        let mut all = vec![("PATH", path), ("HOME", CODING.home.clone().into())];
        let fixed = CODING.environment.iter();
        all.extend(fixed.map(|(name, value)| (&**name, value.into())));
        for (name, value) in [
            ("GIT_AUTHOR_NAME", &self.author),
            ("GIT_AUTHOR_EMAIL", &CODING.email),
            ("GIT_COMMITTER_NAME", &self.author),
            ("GIT_COMMITTER_EMAIL", &CODING.email),
        ] {
            all.push((name, value.into()));
        }
        if let Some(port) = port {
            all.push(("PORT", port.to_string().into()));
            all.push(("HOST", CODING.background.host.clone().into()));
        }
        all
    }
}

/// Finds the folder that a command is to run in. Nothing when that could not be looked for.
pub(crate) async fn bind(asked: Bind, setting: Setting) -> Option<Result<PathBuf, No>> {
    spawn_blocking(move || setting.folder(&asked.folder))
        .await
        .ok()
}

pub(crate) async fn run(
    commands: &Commands,
    asked: Asked,
    setting: Setting,
    stop: Stop,
) -> Result<Done, No> {
    let made = spawn_blocking(move || (setting.job(asked, None), setting)).await;
    let (job, setting) = made.map_err(|_| not_started("panic"))?;
    let ran = commands.run(job?, stop).await?;
    let limits = &setting.limits;
    let late = say_coding("late", &[("seconds", &limits.seconds())]);
    let done = limits.told(&ran, &late);
    if ran.ended
        && ran.status == Some(CODING.fence.failed)
        && ran.output.starts_with("run_command:")
    {
        let why = say_coding("fenced", &[]);
        let output = done.text.split_once('\n').map_or("", |(_, output)| output);
        return Ok(Done {
            acted: false,
            ..Done::cut_short("Failed", &why, &why, output)
        });
    }
    Ok(done)
}

pub(crate) async fn start(
    commands: &Commands,
    start: Start,
    setting: Setting,
    stop: &Stop,
) -> Result<Done, No> {
    let Start { asked, id, whose } = start;
    let made = spawn_blocking(move || {
        let command = asked.command.clone();
        let port = free_port().map_err(|error| not_started(&format!("{:?}", error.kind())))?;
        let job = setting.job(asked, Some(port))?;
        Ok(New {
            id,
            whose,
            command,
            port,
            hours: setting.background_max_s / 3600.0,
            most: setting.max_background,
            room: setting.limits.room,
            job,
        })
    });
    let new = made.await.map_err(|_| not_started("panic"))??;
    background::start(commands, new, stop).await
}

/// A folder of tools that a command does not get. Its path is the user's, and stays out of the log.
fn left_out(error: Errno) {
    request::event(
        Level::Warning,
        "commands.tools_left_out",
        "A folder of tools could not be opened, and a command goes without it",
    )
    .error(format!("{:?}", error.kind()))
    .write();
}
