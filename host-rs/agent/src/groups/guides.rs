//! What Jarvis reads of itself: its guides and Omarchy's (`jarvis_host/rustguides.py`), and what it goes by
//! now with its own settings files (`rustabout.py`). The toolbox finds and words all of it. It is told
//! where that lies, and no path comes from the model.

use std::{
    collections::HashMap,
    env,
    path::{Path, PathBuf, absolute},
    sync::{Arc, LazyLock, Mutex, PoisonError},
    time::Duration,
};

use jarvis_operations::{Channel, part, pc};
use jarvis_program::words::fill;
use jarvis_services::{Place, workspace};
use jarvis_tools_guides::Library;
use jarvis_tools_pc::boundary::Opened;
use serde::Deserialize as _;
use serde_json::{Map, Value, json};

use crate::tool::{Asked, Desk, Done, Failed, Group, How, Nobody, OWN};

const READS: &str = "read_skill";
const OMARCHY: &str = "os_skill";
const ABOUT: &str = "about_jarvis";
const FILES: &str = "read_jarvis_file";
/// For a call that hangs. Each of them only reads.
const WITHIN: Duration = Duration::from_secs(10);
/// The words of a settings file.
const ORIGIN: &str = "file";
/// The sections of the settings that something is told of.
const TOLD: [&str; 9] = [
    "persona",
    "audio",
    "strata",
    "model",
    "boundaries",
    "shell",
    "acp",
    "privacy",
    "data_dir",
];

static SKILLS: LazyLock<Value> = LazyLock::new(|| {
    let facts = include_str!("../../../../contracts/skills.json");
    serde_json::from_str(facts).expect("the facts of guides are JSON")
});
static STATS: LazyLock<Value> = LazyLock::new(|| {
    let facts = include_str!("../../../../contracts/processes.json");
    let facts: Value = serde_json::from_str(facts).expect("the facts of processes are JSON");
    facts["stats"].clone()
});

fn say(what: &str, with: &[(&str, &str)]) -> String {
    let words = &SKILLS["said"]["values"][what];
    fill(words.as_str().unwrap_or_default(), with)
}

/// The guides of these settings. They are read once: their list in a prompt and their texts are of one
/// time. `None` when `[plugins]` cannot be used.
pub fn library(values: &Map<String, Value>, place: &Place) -> Option<Arc<Library>> {
    type Kept = HashMap<(PathBuf, PathBuf, String), Arc<Library>>;
    static READ: LazyLock<Mutex<Kept>> = LazyLock::new(Mutex::default);
    let own = Path::new(&place.config).join("skills");
    let plugins = Path::new(values["data_dir"].as_str().unwrap_or_default()).join("plugins");
    let settings = &values["plugins"];
    let mut read = READ.lock().unwrap_or_else(PoisonError::into_inner);
    let key = (own, plugins, settings.to_string());
    if let Some(library) = read.get(&key) {
        return Some(library.clone());
    }
    let library = Arc::new(Library::of_desktop(&key.0, &key.1, settings.clone())?);
    read.insert(key, library.clone());
    Some(library)
}

/// The folders of a kind in words. One inside of another adds nothing.
fn shown(roots: &[&str]) -> String {
    let within = |root: &str, other: &str| {
        let below = format!("{root}/");
        other != root && below.starts_with(&format!("{}/", other.trim_end_matches('/')))
    };
    let mut names: Vec<String> = Vec::new();
    for root in roots {
        if roots.iter().any(|other| within(root, other)) {
            continue;
        }
        let name = format!("`{}`", if *root == "~" { "~/" } else { root });
        if !names.contains(&name) {
            names.push(name);
        }
    }
    match names.pop() {
        None => say("nowhere", &[]),
        Some(last) if names.is_empty() => last,
        Some(last) => format!("{}{}{last}", names.join(", "), say("and", &[])),
    }
}

/// The folders of `[files]` as the profile in use has them.
fn opened(values: &Map<String, Value>, place: &Place) -> Option<Opened> {
    let opened = Opened::deserialize(&values["files"]).ok()?;
    Some(if place.sandbox {
        opened.in_sandbox()
    } else {
        opened
    })
}

/// What Jarvis's own guides say of the user's settings (`values_for` of `jarvis_host/skills.py`).
fn filled_in(desk: &Desk) -> Option<Value> {
    let (values, place) = (&desk.values, &desk.place);
    let opened = opened(values, place)?;
    let home = place.home();
    let own = &*opened.workspace;
    let has_own = workspace::trouble(&opened.workspace(home), false).is_none();
    let with_own = |roots: &'_ [String]| -> Vec<String> {
        let own = has_own.then(|| own.to_owned());
        roots.iter().cloned().chain(own).collect()
    };
    let (read, write) = (with_own(&opened.read_roots), with_own(&opened.write_roots));
    let is_own = |roots: &[String]| roots.iter().all(|root| root == own);
    let shut = place.protected();
    let hidden = opened.hidden_allow.iter().filter(|entry| {
        let path = home.join(entry);
        !shut.iter().any(|folder| path.starts_with(folder))
    });
    let hidden: Vec<_> = hidden.map(|entry| format!("`~/{entry}`")).collect();
    let in_own = if has_own {
        say("workspace", &[("folder", own)])
    } else {
        say("no_workspace", &[])
    };
    let paths = if has_own && is_own(&read) && is_own(&write) {
        say("only_workspace", &[("folder", own)])
    } else {
        say("paths", &[("workspace", &in_own)])
    };
    let texts = |roots: &[String]| shown(&roots.iter().map(String::as_str).collect::<Vec<_>>());
    let reply = usize::try_from(desk.limits.reply_tokens).unwrap_or(usize::MAX);
    let full = STATS["nearly_full"].as_f64().unwrap_or_default() * 100.0;
    let is_local = values["strata"]["mode"] == "local";
    Some(json!({
        "read_folders": texts(&read),
        "write_folders": texts(&write),
        "workspace_rule": in_own,
        "path_rule": paths,
        "settings_rule": if hidden.is_empty() {
            say("no_hidden", &[])
        } else {
            say("hidden", &[("opened", &hidden.join(", "))])
        },
        "part_chars": part(reply).to_string(),
        "hot_c": STATS["hot_c"].to_string(),
        "full_percent": format!("{full:.0}"),
        "model_vram": if is_local { say("model", &[]) } else { String::new() },
    }))
}

/// Every folder that programs are looked for in, from wherever the one who looks is.
fn search(place: &Place) -> String {
    let folders = env::split_paths(&place.search).filter_map(|folder| {
        let folder = if folder.as_os_str().is_empty() {
            env::current_dir()
        } else {
            absolute(folder)
        };
        folder.ok()?.into_os_string().into_string().ok()
    });
    folders.collect::<Vec<_>>().join(":")
}

/// The folder of T3 Code.
fn t3(place: &Place) -> PathBuf {
    let set = env::var_os("T3CODE_HOME").filter(|set| !set.is_empty());
    let folder = set.map_or_else(|| place.home().join(".t3"), PathBuf::from);
    absolute(&folder).unwrap_or(folder)
}

pub struct Guides {
    library: Option<Arc<Library>>,
    session: String,
}

impl Guides {
    pub fn new(values: &Map<String, Value>, place: &Place, session: &str) -> Self {
        Self {
            library: library(values, place),
            session: session.into(),
        }
    }

    /// What `about_jarvis` tells the user of this computer from.
    fn here(&self, desk: &Desk) -> Option<Value> {
        let (values, place, limits) = (&desk.values, &desk.place, &desk.limits);
        let told = TOLD.iter().filter_map(|name| {
            let section = values.get(*name)?;
            Some(((*name).to_owned(), section.clone()))
        });
        let mut settings: Value = told.collect::<Map<_, _>>().into();
        let opened = opened(values, place)?;
        settings["files"] = json!({
            "read_roots": opened.read_roots,
            "write_roots": opened.write_roots,
            "workspace": opened.workspace,
        });
        let program = settings["acp"]["t3_command"].as_str();
        if let Some(program) = program.filter(|program| program.contains('/')) {
            // The toolbox may be in another folder.
            settings["acp"]["t3_command"] = json!(absolute(program).ok()?);
        }
        let session = Some(&self.session).filter(|session| !session.is_empty());
        let transcripts = Path::new(&place.state).join("transcripts");
        Some(json!({
            "version": desk.version,
            "profile": if place.sandbox { "sandbox" } else { "live" },
            "channel": if desk.channel == Channel::Voice { "voice" } else { "chat" },
            "settings": settings,
            "limits": {
                "steps": limits.max_steps,
                "calls": limits.max_tool_calls,
                "reply": limits.reply_tokens,
                "memory": limits.memory_tokens,
                "detail": if limits.keeps_work { "full" } else { "condensed" },
            },
            "files": files(desk)?,
            "state": place.state,
            "session": session.map(|session| transcripts.join(format!("{session}.jsonl"))),
            "model": null,
            "t3": {"home": t3(place), "search": search(place)},
        }))
    }

    /// What the toolbox must know for a call. `None` where the settings cannot be used.
    fn setting(&self, asked: &Asked<'_>) -> Option<Value> {
        let (args, desk) = (asked.args, asked.desk);
        match &*asked.tool.name {
            READS => {
                let name = args.get("name")?.as_str()?;
                let has = |tool: &str| desk.offered.iter().any(|offered| offered == tool);
                Some(json!({
                    "guide": self.library.as_ref()?.guide(name, has),
                    "values": filled_in(desk)?,
                    "offered": desk.offered,
                    "room": desk.limits.tool_text_chars,
                }))
            }
            OMARCHY => Some(json!({
                "root": SKILLS["omarchy"]["root"],
                // Root's, who installed them.
                "owner": 0,
                // The very files that the tool was offered with.
                "listed": asked.tool.parameters["properties"]["file"]["enum"],
                "room": desk.limits.tool_text_chars,
            })),
            ABOUT => Some(json!({"here": self.here(desk)?})),
            _ => Some(files(desk)?),
        }
    }
}

/// Where Jarvis's own settings files lie.
fn files(desk: &Desk) -> Option<Value> {
    let (values, place) = (&desk.values, &desk.place);
    let boundary = pc::boundary(values, place, false)?;
    let files = pc::own_files(values, place, boundary, desk.limits.tool_text_chars)?;
    Some(json!(files))
}

impl Group for Guides {
    fn has(&self, tool: &str) -> bool {
        [READS, OMARCHY, ABOUT, FILES].contains(&tool)
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let tool = &*asked.tool.name;
        let missing = SKILLS["said"]["read"]["no_answer"].as_str();
        let missing = missing.unwrap_or_default();
        let setting = self.setting(asked);
        let setting = setting.ok_or_else(|| Failed::new(How::Broken, "the settings"))?;
        let (args, session) = match tool {
            READS => (
                json!({"part": asked.args.get("part").unwrap_or(&json!(1))}),
                "guides",
            ),
            OMARCHY => (json!(asked.args), "guides"),
            ABOUT => (json!({}), "about"),
            _ => (json!(asked.args), "about"),
        };
        let answer = asked.desk.ask(tool, args, setting, WITHIN, session, Nobody);
        let said = answer.read(missing)?;
        let failed = &said["failed"];
        if failed.is_object() {
            let why = failed["text"].as_str().unwrap_or_default();
            let origin = if failed["is_data"] == true {
                ORIGIN
            } else {
                OWN
            };
            return Err(Failed::new(How::Failed, why).said_by(origin, ""));
        }
        let done = &said["done"];
        let text = |name: &str| done[name].as_str().map(str::to_owned);
        let read = match tool {
            ABOUT => done.as_str().map(Done::of),
            FILES => done.as_str().map(|text| Done {
                origin: ORIGIN.into(),
                ..Done::of(text)
            }),
            _ => text("text")
                .zip(text("origin"))
                .map(|(words, origin)| Done {
                    origin,
                    note: text("note").unwrap_or_default(),
                    ..Done::of(words)
                }),
        };
        read.ok_or_else(|| Failed::new(How::Failed, missing))
    }
}
