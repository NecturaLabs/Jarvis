//! Commands of the user, in Jarvis's folder or in a project's sandbox, and the power of the PC
//! (`pc/rustshell.py`, `pc/rustcoding.py`, `pc/rustdesktop.py`). Only the user's own request, made now,
//! runs one: what was heard, what fell due, and for `pc_shell` whatever read text of others, does not.
//!
//! The toolbox ends a command with its request, and those in the background with the conversation.

use std::{
    path::{Path, PathBuf},
    sync::LazyLock,
    time::Duration,
};

use jarvis_gate::{Args, OwnerOnly};
use jarvis_operations::pc;
use jarvis_program::{pyjson::quoted, words::fill};
use jarvis_records::bytes;
use jarvis_services::Place;
use jarvis_system::{scope::END, until::Until};
use jarvis_tools_pc::{serious::serious_command, shell::start};
use serde_json::{Map, Value, json};

use super::desktop::{self, SESSION_BUS};
use crate::tool::{Answer, Asked, Desk, Done, Facts, Failed, GATE, Group, How, Nobody, OWN};

const SHELL: &str = "pc_shell";
const RUNS: &str = "run_command";
const STOPS: &str = "stop_command";
const POWER: &str = "pc_power";
const SESSION: &str = "commands";
/// To end a command, see it gone and read what was left takes three times as long as its manager gets.
const ENDING: Duration = Duration::from_secs(END.as_secs() * 4);
const BWRAP: &str = "/usr/bin/bwrap";
/// Where `systemctl`, `systemd-run` and `uwsm` are.
const PROGRAMS: &str = "/usr/bin";
/// The output of a command.
const ORIGIN: &str = "shell";

static FACTS: LazyLock<[Value; 3]> = LazyLock::new(|| {
    [
        include_str!("../../../../contracts/shell.json"),
        include_str!("../../../../contracts/coding.json"),
        include_str!("../../../../contracts/media.json"),
    ]
    .map(|facts| serde_json::from_str(facts).expect("a contract is JSON"))
});

fn say(what: &str, with: &[(&str, &str)]) -> String {
    fill(FACTS[0]["said"][what].as_str().unwrap_or_default(), with)
}

fn say_coding(what: &str, with: &[(&str, &str)]) -> String {
    fill(FACTS[1]["said"][what].as_str().unwrap_or_default(), with)
}

pub struct Commands {
    home: PathBuf,
    workspace: Option<PathBuf>,
    /// What the toolbox knows of a project's sandbox.
    project: Value,
    settings: Map<String, Value>,
    /// Whose the commands in the background are.
    whose: String,
}

fn text<'a>(args: &'a Args, name: &str) -> &'a str {
    args.get(name).and_then(Value::as_str).unwrap_or_default()
}

/// What tells one command, or one in the background, from another.
fn name<const N: usize>() -> Result<String, Failed> {
    let random = bytes::random::<N>().map_err(|_| not_started())?;
    Ok(bytes::hex(&random))
}

fn not_started() -> Failed {
    Failed::new(How::Failed, say("not_started", &[]))
}

/// These settings of a section, by the names that the toolbox has for them too.
fn some(section: &Value, names: &[&str]) -> Value {
    let some = names
        .iter()
        .map(|name| ((*name).to_owned(), section[*name].clone()));
    Value::Object(some.collect())
}

const LIMITS: [&str; 4] = ["timeout_s", "memory_max_mib", "cpu_percent", "tasks_max"];

impl Commands {
    pub fn new(values: &Map<String, Value>, place: &Place, session: &str) -> Self {
        let boundary = pc::boundary(values, place, true);
        let coding = &values["coding"]["shell"];
        let tools = coding["tool_paths"].as_array().into_iter().flatten();
        let tools = tools.filter_map(Value::as_str).map(|path| {
            let below = match path.strip_prefix('~') {
                Some("") => Some(""),
                Some(below) => below.strip_prefix('/'),
                None => None,
            };
            let whole = below.map_or_else(|| path.into(), |below| place.home().join(below));
            whole.components().collect()
        });
        let mut project = some(coding, &LIMITS);
        project["background_max_s"] = coding["background_max_s"].clone();
        project["max_background"] = coding["max_background"].clone();
        project["tools"] = json!(tools.collect::<Vec<PathBuf>>());
        project["author"] = values["persona"]["name"].clone();
        project["bwrap"] = BWRAP.into();
        project["boundary"] = json!(boundary);
        Self {
            home: place.home().into(),
            workspace: boundary.and_then(|boundary| boundary.workspace),
            project,
            settings: values.clone(),
            // One without a name, as no transcripts are kept, is still not another.
            whose: if session.is_empty() {
                name::<6>().unwrap_or_default()
            } else {
                session.into()
            },
        }
    }

    /// Refuses a command to all but the user, asking for it now.
    fn allows(asked: &Asked<'_>) -> Result<(), Failed> {
        let is_shell = asked.tool.name == SHELL;
        asked.moment.allows(&OwnerOnly {
            action: if is_shell {
                say("action", &[])
            } else {
                say_coding("action", &[])
            },
            allow_delegated: false,
            allow_scheduled: false,
            allow_overlap: false,
            allowed_outside: is_shell.then(Vec::new),
        })
    }

    /// Only the user's own request, made now, changes the power or calls a change off.
    fn may_power(asked: &Asked<'_>) -> Result<(), Failed> {
        asked.moment.allows(&OwnerOnly {
            action: desktop::say("power", "action", &[]),
            allow_delegated: false,
            allow_scheduled: false,
            allow_overlap: true,
            allowed_outside: None,
        })
    }

    fn power(asked: &Asked<'_>) -> Value {
        json!({
            "caller": desktop::caller(asked),
            "programs": PROGRAMS,
            "environment": desktop::environment(&SESSION_BUS),
        })
    }

    fn ask(&self, desk: &Desk, name: &str, args: Value, within: Duration) -> Answer {
        let mut setting = if name == SHELL {
            let mut setting = some(&self.settings["shell"], &LIMITS);
            setting["home"] = json!(self.home);
            setting["workspace"] = json!(self.workspace);
            setting
        } else {
            self.project.clone()
        };
        setting["room"] = desk.limits.tool_text_chars.into();
        desk.ask(name, args, setting, within, SESSION, Nobody)
    }

    /// Runs a command in a scope of its own, for `limit` at most, and says how it ended.
    fn command(&self, asked: &Asked<'_>, name: &str, mut args: Value) -> Result<Done, Failed> {
        let limit = match name {
            SHELL => &self.settings["shell"]["timeout_s"],
            RUNS => &self.project["timeout_s"],
            _ => &FACTS[1]["background"]["settle_s"],
        };
        let limit = Duration::try_from_secs_f64(limit.as_f64().unwrap_or_default());
        // It is not started later: nobody would wait for it, or could end it.
        args["until"] = json!(Until::after(ENDING / 4));
        let within = limit.unwrap_or_default() + ENDING;
        // One that is not waited for any more is ended by the toolbox.
        let said = match self.ask(asked.desk, name, args, within) {
            Answer::Said(said) => said,
            Answer::NotTaken => return Err(not_started()),
            Answer::Unknown => return Err(Failed::new(How::Uncertain, say("lost", &[]))),
        };
        if said["stopped"] == true {
            return Err(if said["ended"] == true {
                stopped()
            } else {
                Failed::new(How::Uncertain, say("left", &[]))
            });
        }
        if said["failed"].is_object() {
            return Err(not_run(&said["failed"]));
        }
        Ok(ended(&said["done"], ORIGIN))
    }

    /// Starts a command, or has one go on in the background.
    fn run_command(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let mut args = json!({
            "command": text(asked.args, "command"),
            "folder": text(asked.args, "folder"),
            "unit": format!("jarvis-coding-{}", name::<6>()?),
        });
        if asked.args.get("background").is_none_or(|it| it != true) {
            return self.command(asked, RUNS, args);
        }
        let id = name::<3>()?;
        args["id"] = (*id).into();
        args["whose"] = (*self.whose).into();
        let done = self.command(asked, "start_command", args)?;
        if done.is_ok && asked.desk.stop.is_set() {
            // Nobody would be told that it goes on.
            let end = self.stop(asked.desk, &id);
            return Err(if end.is_ok_and(|end| end.is_ok || !end.has_acted) {
                stopped()
            } else {
                Failed::new(How::Uncertain, say("left", &[]))
            });
        }
        Ok(done)
    }

    fn stop(&self, desk: &Desk, id: &str) -> Result<Done, Failed> {
        let args = json!({"id": id, "whose": self.whose, "says_unknown": true});
        let said = self.ask(desk, STOPS, args, ENDING);
        Ok(ended(&said.done(&say("left", &[]))?["done"], OWN))
    }

    /// The folder that a command starts in, by the words for it.
    fn shown(&self, folder: &Path) -> String {
        if folder == self.home {
            return say("home", &[]);
        }
        if self.workspace.as_deref() == Some(folder) {
            return say("workspace", &[]);
        }
        let (what, path) = match folder.strip_prefix(&self.home) {
            Ok(below) => ("below_home", below),
            Err(_) => ("elsewhere", folder),
        };
        say(what, &[("path", &path.to_string_lossy())])
    }
}

fn stopped() -> Failed {
    let why = &FACTS[2]["said"]["watch"]["stopped"];
    Failed::new(How::Stopped, why.as_str().unwrap_or_default())
}

/// Why nothing was run. A path in it may be of anyone's choosing.
fn not_run(failed: &Value) -> Failed {
    let text = |name: &str| failed[name].as_str().unwrap_or_default();
    let how = if text("kind") == "refused" {
        How::Refused
    } else {
        How::Failed
    };
    let origin = if failed["names_paths"] == true {
        "file"
    } else {
        OWN
    };
    Failed::new(how, text("text")).said_by(origin, text("note"))
}

fn ended(done: &Value, origin: &str) -> Done {
    let text = |name: &str| done[name].as_str().unwrap_or_default();
    Done {
        origin: origin.into(),
        is_ok: done["ok"] == true,
        spoken: text("spoken").into(),
        has_acted: done["acted"] == true,
        ..Done::of(text("text"))
    }
}

/// Whether text that came from off this PC is in the request, or in what it remembers.
fn has_text_of_others(asked: &Asked<'_>) -> bool {
    let is_among = |list: &str, origin: &str| {
        let list = GATE["origins"][list].as_array();
        list.is_some_and(|list| list.iter().any(|one| one == origin))
    };
    let mut outside = asked.moment.request.outside.iter();
    outside.any(|one| !is_among("on_the_pc", one) && !is_among("remembered_on_the_pc", one))
}

impl Group for Commands {
    fn has(&self, tool: &str) -> bool {
        [SHELL, RUNS, STOPS, POWER].contains(&tool)
    }

    /// What a command does decides whether it is serious, and in a project what the request read as well:
    /// that text may have asked for it.
    fn facts(&self, asked: &Asked<'_>) -> Result<Facts, Failed> {
        let serious = match &*asked.tool.name {
            POWER if text(asked.args, "action") != "cancel" => {
                desktop::say("power", "serious", &[])
            }
            RUNS if has_text_of_others(asked) => say_coding("outside_text", &[]),
            SHELL | RUNS => serious_command(text(asked.args, "command"))
                .unwrap_or_default()
                .into(),
            _ => String::new(),
        };
        Ok(Facts {
            serious,
            ..Facts::default()
        })
    }

    /// Refuses a request that is not the user's own, and binds the folder that a command runs in.
    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        let mut args = asked.args.clone();
        match &*asked.tool.name {
            SHELL => {
                Self::allows(asked)?;
                let start = start(&self.home, self.workspace.as_ref());
                args.insert("start".into(), json!(start));
            }
            RUNS => {
                Self::allows(asked)?;
                let folder = json!({"folder": text(&args, "folder")});
                let said = self.ask(asked.desk, "bind_project", folder, ENDING);
                let said = said.read(&say("not_started", &[]))?;
                if said["failed"].is_object() {
                    return Err(not_run(&said["failed"]));
                }
                args.insert("folder".into(), said["done"].clone());
            }
            POWER => {
                Self::may_power(asked)?;
                let missing = desktop::say("power", "unset", &[]);
                let setting = Self::power(asked);
                desktop::look(asked, "check_power", json!(args), setting, &missing)?;
            }
            _ => {}
        }
        Ok(args)
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        match &*asked.tool.name {
            SHELL => {
                Self::allows(asked)?;
                let args = json!({
                    "command": text(asked.args, "command"),
                    "start": asked.args.get("start"),
                    "unit": format!("jarvis-shell-{}", name::<6>()?),
                });
                let done = self.command(asked, SHELL, args)?;
                Ok(Done {
                    has_acted: !done.is_ok,
                    ..done
                })
            }
            RUNS => {
                Self::allows(asked)?;
                self.run_command(asked)
            }
            POWER => {
                Self::may_power(asked)?;
                let missing = desktop::say("power", "unset", &[]);
                let (args, setting) = (json!(asked.args), Self::power(asked));
                let done = desktop::act(asked, POWER, args, setting, &missing, OWN)?;
                Ok(ended(&done, OWN))
            }
            _ => self.stop(asked.desk, text(asked.args, "id")),
        }
    }

    fn summary(&self, asked: &Asked<'_>) -> String {
        let args = asked.args;
        let command = text(args, "command");
        match &*asked.tool.name {
            SHELL => {
                let bound = args.get("start").and_then(Value::as_str).map(Path::new);
                let folder = bound.unwrap_or_else(|| start(&self.home, self.workspace.as_ref()));
                let with = [
                    ("command", &*quoted(command)),
                    ("folder", &self.shown(folder)),
                ];
                say("summary", &with)
            }
            RUNS => {
                let folder = Path::new(text(args, "folder")).file_name();
                let folder = folder.unwrap_or_default().to_string_lossy();
                say_coding("summary", &[("name", &folder), ("command", command)])
            }
            POWER => desktop::say("power", text(args, "action"), &[]),
            _ => asked.tool.summary(args).unwrap_or_default(),
        }
    }

    fn left(&self, desk: &Desk) {
        let _ = self.ask(desk, "stop_commands", json!({"whose": self.whose}), ENDING);
    }
}
