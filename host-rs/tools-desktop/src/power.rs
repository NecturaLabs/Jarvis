//! `pc_power`: suspend, restart, shut down or log out, ten seconds after the call, so that Jarvis can
//! answer first and the user can call it off.
//!
//! A timer of the user's own systemd does it. Whether the user may is for logind to say.

use std::{io, path::PathBuf};

use jarvis_system::until::Until;
use serde::{Deserialize, Serialize};

use crate::{
    caller::{Caller, asked_now, own_words_only},
    facts::{FACTS, say},
    failed::Failed,
    going::Going,
    open::may_begin,
    run::{Environment, Limits, Ran, said},
};

/// More than these programs write.
const OUTPUT: u64 = 1 << 16;

#[derive(Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Action {
    Suspend,
    Restart,
    ShutDown,
    LogOut,
    Cancel,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Asked {
    action: Action,
}

#[derive(Debug, Serialize)]
pub struct Checked {}

/// What came of it.
#[derive(Debug, Serialize)]
pub struct Said {
    text: String,
    ok: bool,
    acted: bool,
}

#[derive(Deserialize)]
pub struct Setting {
    caller: Option<Caller>,
    /// Where `systemd-run`, `systemctl` and `uwsm` are. A call that does not say so does nothing.
    programs: PathBuf,
    environment: Environment,
    #[serde(default)]
    pub until: Until,
}

impl Setting {
    pub fn at<'a>(&'a self, going: &'a Going<'a>) -> Power<'a> {
        let mut environment = self.environment.clone();
        let programs = self.programs.to_string_lossy().into_owned();
        environment.insert("PATH".to_owned(), programs);
        Power {
            setting: self,
            environment,
            going,
        }
    }
}

pub struct Power<'a> {
    setting: &'a Setting,
    /// It looks for programs where the setting says, and nowhere else.
    environment: Environment,
    going: &'a Going<'a>,
}

impl Power<'_> {
    /// Refuses all but what the user asks for now.
    pub fn check(&self, asked: &Asked) -> Result<Checked, Failed> {
        let action = say("power", "action", &[]);
        if asked.action == Action::Cancel {
            asked_now(self.setting.caller.as_ref(), &action)?;
        } else {
            own_words_only(self.setting.caller.as_ref(), &action)?;
        }
        if asked.action == Action::LogOut && !self.setting.programs.join("uwsm").is_file() {
            return Err(Failed::new(say("power", "no_log_out", &[])));
        }
        Ok(Checked {})
    }

    pub fn call(&self, asked: &Asked) -> Result<Said, Failed> {
        self.check(asked)?;
        let change: &[&str] = match asked.action {
            Action::Suspend => &["systemctl", "suspend"],
            Action::Restart => &["systemctl", "reboot", "--no-wall"],
            Action::ShutDown => &["systemctl", "poweroff", "--no-wall"],
            Action::LogOut => &["uwsm", "stop"],
            Action::Cancel => return self.cancel(),
        };
        self.set(asked.action, change)
    }

    /// Has the change made in ten seconds. A change that the system refuses leaves nothing behind that
    /// would block the next.
    fn set(&self, action: Action, change: &[&str]) -> Result<Said, Failed> {
        let words = say("power", action.name(), &[]);
        let (unit, delay) = (&FACTS.power.unit, FACTS.power.delay_s);
        let program = self.place(change[0]);
        let mut args = vec![
            "--user".to_owned(),
            format!("--unit={unit}"),
            format!("--on-active={delay}"),
            "--timer-property=AccuracySec=1s".to_owned(),
            "--collect".to_owned(),
            format!("--description=Jarvis: {words}"),
            "--".to_owned(),
            program,
        ];
        args.extend(change[1..].iter().map(|word| (*word).to_owned()));
        may_begin(self.going, "power")?;
        let ran = self.run("systemd-run", &args)?;
        if !ran.done {
            let said = String::from_utf8_lossy(if ran.errors.is_empty() {
                &ran.output
            } else {
                &ran.errors
            });
            let waits = said.contains("already") || said.contains("exists");
            let what = if waits { "waits" } else { "unset" };
            return Err(Failed::new(say("power", what, &[])));
        }
        let what = if action == Action::LogOut {
            say("power", "log_out_owner", &[])
        } else {
            words
        };
        Ok(Said {
            text: say("power", "set", &[("what", &what)]),
            ok: true,
            acted: true,
        })
    }

    /// Stops the timer, then the service, each on its own, and clears a failed service: one `stop` of both
    /// fails whole when the timer is gone.
    fn cancel(&self) -> Result<Said, Failed> {
        let unit = &FACTS.power.unit;
        let systemctl = |args: [&str; 2]| {
            let args = ["--user", args[0], args[1]].map(ToOwned::to_owned);
            self.run("systemctl", &args).map(|ran| ran.done)
        };
        may_begin(self.going, "power")?;
        let timer = systemctl(["stop", &format!("{unit}.timer")])?;
        let service = systemctl(["stop", &format!("{unit}.service")])?;
        let failed = systemctl(["reset-failed", &format!("{unit}.service")])?;
        // One that was there and had not failed was running.
        let (what, ok, acted) = match (timer, service, failed) {
            (true, ..) => ("called_off", true, true),
            (false, true, false) => ("begun", false, true),
            _ => ("nothing_waits", true, false),
        };
        Ok(Said {
            text: say("power", what, &[]),
            ok,
            acted,
        })
    }

    fn place(&self, program: &str) -> String {
        self.setting
            .programs
            .join(program)
            .to_string_lossy()
            .into_owned()
    }

    fn run(&self, program: &str, args: &[String]) -> Result<Ran, Failed> {
        let limits = Limits {
            time: FACTS.limits.power(),
            is_stopped: &|| false,
            output: OUTPUT,
        };
        let args: Vec<_> = args.iter().map(String::as_str).collect();
        said(program, &args, &self.environment, &limits).map_err(|error| match error.kind() {
            io::ErrorKind::TimedOut => {
                let seconds = FACTS.limits.power().as_secs().to_string();
                let with = [("program", &*self.place(program)), ("seconds", &*seconds)];
                let why = say("power", "slow", &with);
                Failed::uncertain(say("power", "unanswered", &[("why", &why)]))
            }
            _ => Failed::new(say("power", "unset", &[])),
        })
    }
}

impl Action {
    fn name(self) -> &'static str {
        match self {
            Self::Suspend => "suspend",
            Self::Restart => "restart",
            Self::ShutDown => "shut_down",
            Self::LogOut => "log_out",
            Self::Cancel => "cancel",
        }
    }
}
