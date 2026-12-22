//! `pc_shell`: one command in the user's own words, run once by the shell.
//!
//! It may do whatever the user's own programs may. A systemd scope caps its memory, tasks and time and
//! ends with it, `setpriv` keeps `sudo` from giving it more rights, and it gets no variable of this
//! program's.

use std::{
    path::{Path, PathBuf},
    time::Duration,
};

use jarvis_system::{
    clock::Until,
    scope::{Job, Ran, SYSTEMD_RUN, Stop},
};
use jarvis_tools_web::text::cut_inert;
use serde::{Deserialize, Serialize};

use crate::{
    commands::{Commands, No},
    facts::{SHELL, said, say_shell},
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
    timeout_s: f64,
    memory_max_mib: u64,
    cpu_percent: u64,
    tasks_max: u64,
    /// Characters that the result may hold.
    room: usize,
}

/// How a command ended, and what it said.
#[derive(Debug, PartialEq, Eq, Serialize)]
pub struct Done {
    pub text: String,
    /// Said aloud, where that is something else than the text.
    pub spoken: String,
    pub ok: bool,
}

impl Setting {
    /// Where a command starts. The workspace counts only as itself: a link, or a folder behind one, is
    /// another.
    fn place(&self) -> &Path {
        let itself = |folder: &&PathBuf| {
            folder.symlink_metadata().is_ok_and(|found| found.is_dir()) && real(folder) == **folder
        };
        self.workspace.as_ref().filter(itself).unwrap_or(&self.home)
    }

    fn command_line(&self, asked: &Asked, start: &Path) -> Vec<String> {
        let programs = &SHELL.programs;
        let limits = [
            format!("MemoryMax={}M", self.memory_max_mib),
            "MemorySwapMax=0".to_owned(),
            format!("CPUQuota={}%", self.cpu_percent),
            format!("TasksMax={}", self.tasks_max),
            format!("RuntimeMaxSec={:.0}", self.timeout_s.ceil()),
        ];
        let mut line = vec![SYSTEMD_RUN.to_owned()];
        // Without the last one systemd fills in `$NAME` from its own variables.
        let how = ["user", "scope", "quiet", "collect", "expand-environment=no"];
        line.extend(how.map(|how| format!("--{how}")));
        line.push(format!("--unit={}", asked.unit));
        // Never the command, which the journal would keep.
        line.push(format!("--description={}", SHELL.description));
        line.push(format!("--working-directory={}", start.display()));
        line.extend(
            limits
                .into_iter()
                .flat_map(|limit| ["-p".to_owned(), limit]),
        );
        line.extend(
            [
                "--",
                &programs.setpriv,
                "--no-new-privs",
                &programs.env,
                "-i",
            ]
            .map(str::to_owned),
        );
        line.extend([
            format!("PATH={}", SHELL.path),
            format!("HOME={}", self.home.display()),
            "LANG=C.UTF-8".to_owned(),
            "TERM=dumb".to_owned(),
        ]);
        line.extend([&programs.sh, "-c", &asked.command].map(str::to_owned));
        line
    }

    fn told(&self, ran: &Ran) -> Done {
        let room = (self.room / 2).max(self.room.saturating_sub(SHELL.headroom));
        let mut output = cut_inert(&ran.output, room).to_owned();
        if output.len() < ran.output.len() {
            let count = output.chars().count().to_string();
            output = format!("{output}\n{}", say_shell("cut", &[("count", &count)]));
        }
        let seconds = general(self.timeout_s);
        let (kind, why, aloud) = match ran.status {
            _ if !ran.ended => ("Uncertain", say_shell("left", &[]), true),
            None => ("Stopped", say_shell("late", &[("seconds", &seconds)]), true),
            Some(0) => {
                return Done {
                    text: format!("{}\n{output}", say_shell("done", &[])),
                    spoken: String::new(),
                    ok: true,
                };
            }
            // A memory limit ends a command with SIGKILL.
            Some(by) if by < 0 => {
                let by = by.unsigned_abs().to_string();
                ("Failed", say_shell("signal", &[("signal", &by)]), false)
            }
            Some(status) => {
                let status = status.to_string();
                ("Failed", say_shell("status", &[("status", &status)]), false)
            }
        };
        Done {
            text: format!("{kind}: {why}.\n{output}"),
            spoken: if aloud { said(&why) } else { String::new() },
            ok: false,
        }
    }
}

/// `format(value, "g")` for the seconds that a command may take: at least 1.
fn general(value: f64) -> String {
    let short = format!("{value:.5e}");
    let whole = short
        .rsplit('e')
        .next()
        .and_then(|power| power.parse().ok());
    let written = format!("{value:.*}", 5_usize.saturating_sub(whole.unwrap_or(0)));
    if !written.contains('.') {
        return written;
    }
    written
        .trim_end_matches('0')
        .trim_end_matches('.')
        .to_owned()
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
    let job = Job {
        command: setting.command_line(asked, place),
        unit: asked.unit.clone(),
        limit: Duration::from_secs_f64(setting.timeout_s),
        until: Some(asked.until),
        keep: setting.room * 4,
        input: None,
        holds: Box::new(()),
    };
    let ran = commands
        .run(job, stop, || say_shell("not_started", &[]))
        .await?;
    Ok(setting.told(&ran))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn setting(room: usize) -> Setting {
        Setting {
            home: "/home/me".into(),
            workspace: None,
            timeout_s: 1.5,
            memory_max_mib: 64,
            cpu_percent: 50,
            tasks_max: 8,
            room,
        }
    }

    fn ran(status: Option<i32>, output: &str, ended: bool) -> Ran {
        Ran {
            status,
            output: output.to_owned(),
            ended,
        }
    }

    #[test]
    fn seconds_are_said_as_python_says_them() {
        for (seconds, said) in [
            (1.0, "1"),
            (1.5, "1.5"),
            (30.0, "30"),
            (99.999_96, "100"),
            (99.508_799, "99.5088"),
            (600.0, "600"),
            (12.345_678_9, "12.3457"),
        ] {
            assert_eq!(general(seconds), said);
        }
    }

    /// What is still running matters more than how the command ended.
    #[test]
    fn a_command_that_did_not_end_by_itself_is_said_aloud() {
        let setting = setting(1000);
        let left = setting.told(&ran(Some(0), "out", false));
        assert!(left.text.starts_with("Uncertain: "), "{}", left.text);
        assert!(!left.ok && !left.spoken.is_empty());
        let late = setting.told(&ran(None, "out", true));
        assert!(late.spoken.contains("after 1.5 seconds"), "{}", late.spoken);
        for (status, said) in [(3, "exit status 3."), (-9, "signal 9, ")] {
            let failed = setting.told(&ran(Some(status), "out", true));
            assert!(failed.text.contains(said), "{}", failed.text);
            assert!(!failed.ok && failed.spoken.is_empty());
        }
        let done = setting.told(&ran(Some(0), "out", true));
        assert_eq!((&*done.text, done.ok), ("Exit status 0.\nout", true));
    }

    #[test]
    fn output_that_is_cut_says_so_in_characters() {
        let cut = setting(400).told(&ran(Some(0), &"é".repeat(500), true));
        assert!(
            cut.text.ends_with("\n[output cut at 200 characters]"),
            "{}",
            cut.text
        );
    }
}
