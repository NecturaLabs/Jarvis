//! `jarvis-web tools`: runs a request's tools that need the network or the profile, for the server.
//!
//! The engine answers a request in a sandbox without a network. A tool that it cannot run itself is asked
//! of the server, which checks the call and hands it to this program, in a second sandbox of the same
//! user. Nothing here talks to a model or decides what to do next.
//!
//! One JSON object a line. The server sends the set-up first ([`settings::First`]).

mod edits;
mod host;
mod inbox;
mod record;
mod refused;
mod settings;
mod shown;
mod sites;
mod state;
mod tree;

use std::{
    io::{self, BufRead, BufReader},
    path::Path,
    process::ExitCode,
    sync::{Arc, mpsc::Receiver},
};

use jarvis_agent::{notes, setup::classes, webprompt};
use jarvis_operations::{
    Ask, Front, Operation, offered,
    web::{catalogue, of_engine},
};
use jarvis_program::log;
use jarvis_services::{Mode, Place, Strata};
use jarvis_settings::folders::Folders;
use jarvis_tools_web::wire::{System, authorities};
use serde_json::{Map, Value, json};

use self::{
    host::{Ground, Work},
    inbox::Inbox,
    settings::First,
};
use crate::engine::toolbox::{PACKAGES, PYTHON};

/// The user's folder.
const WORKSPACE: &str = "/workspace";
/// The certificate authorities that the computer trusts.
const PUBLIC: &str = "/etc/ssl/certs/ca-certificates.crt";
/// The reader of pages.
const READER: [&str; 5] = [PYTHON, "-P", "-s", "-m", "jarvis_host.reader"];

/// What a request's tools are run with.
struct Profile {
    place: Place,
    values: Map<String, Value>,
    tools: Vec<Operation>,
    /// The tools of `OF_ENGINE` that the user shut.
    shut: Vec<&'static str>,
}

impl Profile {
    /// Reads the profile. An error says in a few words what of it cannot be used.
    fn of(first: &First, place: Place, folders: &Folders, root: &str) -> Result<Self, String> {
        let values = place.settings().map_err(|refused| refused.0)?.values;
        let shipped = jarvis_settings::parse("", folders).map_err(|refused| refused.said)?;
        let plugins = shipped.values["plugins"].clone();
        let values = settings::under(first, values, plugins, &place, root);
        let there = settings::there(first, &values, &place);
        let there = there.ok_or("the settings of [files] cannot be used")?;
        classes(&values, &there)?;
        let ask = Ask::of(Front::Web, false, &values, &there);
        let tools = offered(&ask)?;
        let shut = OF_ENGINE.into_iter().filter(|name| ask.off.contains(*name));
        let shut = shut.collect();
        Ok(Self {
            place,
            values,
            tools,
            shut,
        })
    }

    /// The user's folder.
    fn root(&self) -> &str {
        let root = self.values["files"]["workspace"].as_str();
        root.unwrap_or(WORKSPACE)
    }

    /// What the server gives the engine: the instructions and the tools.
    fn described(&self, first: &First) -> Option<Value> {
        let mut elsewhere = of_engine(&self.tools);
        elsewhere.extend(OF_ENGINE.iter().filter(|name| !self.shut.contains(name)));
        // The engine has file tools of its own, with other names and arguments.
        let files = |tool: &&Operation| !FILE_TOOLS.contains(&&*tool.name);
        let told: Vec<_> = self.tools.iter().filter(files).cloned().collect();
        let strata = Strata::read(&self.values, Mode::Normal)?;
        let asks = webprompt::Asks {
            values: &self.values,
            tools: &told,
            elsewhere: &elsewhere,
            is_owner: first.web_owner,
            sees: first.vision,
            window: strata.context,
            version: &first.version,
        };
        let state = Path::new(&self.place.state);
        let said = [
            asks.prompt(),
            notes::day(jiff::ZonedDateTime::now().date()),
            notes::style_for_web(&state.join("persona.json")),
            notes::details(&self.values["owner"], "user"),
            notes::remembered(&state.join("notes.json"), "user"),
        ];
        let mut described = catalogue(&self.tools);
        described["prompt"] = said.concat().into();
        for name in &self.shut {
            described["without"][*name] = true.into();
        }
        Some(described)
    }
}

/// What the engine has with no operation behind it.
const OF_ENGINE: [&str; 2] = ["read_guide", "use_tools"];
const FILE_TOOLS: [&str; 4] = ["list_dir", "read_file", "search_files", "write_file"];

/// The first line, and all that it needs before the first call.
fn ready(
    first: &str,
    lines: impl BufRead + Send + 'static,
) -> Result<(Work, Arc<Inbox>, Receiver<Value>), String> {
    let first: First = serde_json::from_str(first).map_err(|error| error.to_string())?;
    log::set_level(&first.log_level);
    let folders = Folders::of_user().ok_or("there is no home folder")?;
    let place = Place::of_web(&folders).ok_or("a folder's name is no text")?;
    let profile = Profile::of(&first, place, &folders, WORKSPACE)?;
    let described = if first.describe {
        let lacks = "the settings of [strata] cannot be used";
        profile.described(&first).ok_or(lacks)?
    } else {
        json!({})
    };
    let roots = authorities(Path::new(PUBLIC))?;
    let wire = System::new(roots).map_err(|error| error.to_string())?;
    let ground = Ground {
        wire: Arc::new(wire),
        reader: READER.map(str::to_owned).to_vec(),
        packages: PACKAGES.into(),
    };
    let (inbox, calls) = Inbox::listen(lines, io::stdout());
    inbox.beat();
    let work = Work::new(first, profile, inbox.clone(), ground)?;
    inbox.say(&json!({"ready": described}));
    Ok((work, inbox, calls))
}

/// Serves one request's tools until the server's input ends.
pub fn serve() -> ExitCode {
    let mut lines = BufReader::new(io::stdin());
    let mut first = String::new();
    let _ = lines.read_line(&mut first);
    match ready(&first, lines) {
        Ok((mut work, inbox, calls)) => {
            work.go_on(&calls);
            inbox.end();
            ExitCode::SUCCESS
        }
        Err(why) => {
            eprintln!("{why}");
            ExitCode::FAILURE
        }
    }
}
