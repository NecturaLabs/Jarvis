//! What a command may use, and what is said of how it ended.

use std::{ffi::OsString, path::Path};

use jarvis_system::scope::{Ran, SYSTEMD_RUN};
use jarvis_tools_web::text::cut_inert;
use serde::{Deserialize, Serialize};

use crate::facts::{SHELL, said, say_shell};

#[derive(Debug, Deserialize)]
pub struct Limits {
    pub timeout_s: f64,
    memory_max_mib: u64,
    cpu_percent: u64,
    tasks_max: u64,
    /// Characters that the result may hold.
    pub room: usize,
}

/// How a command ended, and what it said.
#[derive(Debug, PartialEq, Eq, Serialize)]
pub struct Done {
    pub text: String,
    /// Said aloud, where that is something else than the text.
    pub spoken: String,
    pub ok: bool,
    /// Whether it may have changed something.
    pub acted: bool,
}

impl Done {
    /// A command that did not end by itself, for the user in words too.
    pub fn cut_short(kind: &str, why: &str, aloud: &str, output: &str) -> Self {
        Self {
            text: format!("{kind}: {why}.\n{output}"),
            spoken: said(aloud),
            ok: false,
            acted: true,
        }
    }
}

impl Limits {
    /// The start of a command line: a scope with these limits that lasts `time_s` at most and starts in
    /// `folder`, and then no more rights than the user has.
    pub fn scope(&self, unit: &str, time_s: f64, folder: Option<&Path>) -> Vec<OsString> {
        let mut line = vec![SYSTEMD_RUN.to_owned()];
        // Without the last one systemd fills in `$NAME` from its own variables.
        let how = ["user", "scope", "quiet", "collect", "expand-environment=no"];
        line.extend(how.map(|how| format!("--{how}")));
        line.push(format!("--unit={unit}"));
        // Never the command, which the journal would keep.
        line.push(format!("--description={}", SHELL.description));
        let mut line: Vec<OsString> = line.into_iter().map(OsString::from).collect();
        if let Some(folder) = folder {
            let mut there = OsString::from("--working-directory=");
            there.push(folder);
            line.push(there);
        }
        for limit in [
            format!("MemoryMax={}M", self.memory_max_mib),
            "MemorySwapMax=0".to_owned(),
            format!("CPUQuota={}%", self.cpu_percent),
            format!("TasksMax={}", self.tasks_max),
            format!("RuntimeMaxSec={:.0}", time_s.ceil()),
        ] {
            line.extend(["-p".into(), limit.into()]);
        }
        line.extend(["--", &SHELL.programs.setpriv, "--no-new-privs"].map(OsString::from));
        line
    }

    /// How long a command may take, as Python writes the number.
    pub fn seconds(&self) -> String {
        general(self.timeout_s)
    }

    /// `late` is what to write when its time ran out.
    pub fn told(&self, ran: &Ran, late: &str) -> Done {
        let room = (self.room / 2).max(self.room.saturating_sub(SHELL.headroom));
        let mut output = cut_inert(&ran.output, room).to_owned();
        if output.len() < ran.output.len() {
            let count = output.chars().count().to_string();
            output = format!("{output}\n{}", say_shell("cut", &[("count", &count)]));
        }
        let why = match ran.status {
            _ if !ran.ended => {
                let left = say_shell("left", &[]);
                return Done::cut_short("Uncertain", &left, &left, &output);
            }
            None => {
                let aloud = say_shell("late", &[("seconds", &self.seconds())]);
                return Done::cut_short("Stopped", late, &aloud, &output);
            }
            Some(0) => {
                return Done {
                    text: format!("{}\n{output}", say_shell("done", &[])),
                    spoken: String::new(),
                    ok: true,
                    acted: true,
                };
            }
            // A memory limit ends a command with SIGKILL.
            Some(by) if by < 0 => {
                say_shell("signal", &[("signal", &by.unsigned_abs().to_string())])
            }
            Some(status) => say_shell("status", &[("status", &status.to_string())]),
        };
        Done {
            text: format!("Failed: {why}.\n{output}"),
            spoken: String::new(),
            ok: false,
            acted: true,
        }
    }
}

/// `format(value, "g")` for a time that a command may take: from 0.0001 to 999,999.
pub fn general(value: f64) -> String {
    let short = format!("{value:.5e}");
    let whole = short
        .rsplit('e')
        .next()
        .and_then(|power| power.parse().ok());
    let places = 5_i32.saturating_sub(whole.unwrap_or(0));
    let written = format!("{value:.*}", usize::try_from(places).unwrap_or(0));
    if !written.contains('.') {
        return written;
    }
    written
        .trim_end_matches('0')
        .trim_end_matches('.')
        .to_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn limits(room: usize) -> Limits {
        Limits {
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
            (60.0 / 3600.0, "0.0166667"),
            (0.5, "0.5"),
            (12.345_678_9, "12.3457"),
        ] {
            assert_eq!(general(seconds), said);
        }
    }

    /// What is still running matters more than how the command ended.
    #[test]
    fn a_command_that_did_not_end_by_itself_is_said_aloud() {
        let limits = limits(1000);
        let left = limits.told(&ran(Some(0), "out", false), "late");
        assert!(left.text.starts_with("Uncertain: "), "{}", left.text);
        assert!(!left.ok && !left.spoken.is_empty());
        let late = limits.told(&ran(None, "out", true), "late");
        assert_eq!(late.text, "Stopped: late.\nout");
        assert!(late.spoken.contains("after 1.5 seconds"), "{}", late.spoken);
        for (status, said) in [(3, "exit status 3."), (-9, "signal 9, ")] {
            let failed = limits.told(&ran(Some(status), "out", true), "late");
            assert!(failed.text.contains(said), "{}", failed.text);
            assert!(!failed.ok && failed.spoken.is_empty());
        }
        let done = limits.told(&ran(Some(0), "out", true), "late");
        assert_eq!((&*done.text, done.ok), ("Exit status 0.\nout", true));
    }

    #[test]
    fn output_that_is_cut_says_so_in_characters() {
        let cut = limits(400).told(&ran(Some(0), &"é".repeat(500), true), "late");
        assert!(
            cut.text.ends_with("\n[output cut at 200 characters]"),
            "{}",
            cut.text
        );
    }
}
