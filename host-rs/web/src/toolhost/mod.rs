//! `jarvis-web tools`: runs a request's tools that need the network or the profile, for the server.
//!
//! The engine answers a request in a sandbox without a network. A tool that it cannot run itself is asked
//! of the server, which checks the call and hands it to this program, in a second sandbox of the same
//! user. Nothing here talks to a model or decides what to do next.
//!
//! One JSON object a line. The server sends the set-up first ([`settings::First`]).

#[cfg_attr(
    not(test),
    expect(dead_code, reason = "the calls that use it come next")
)]
mod edits;
#[cfg_attr(
    not(test),
    expect(dead_code, reason = "the calls that use it come next")
)]
mod record;
#[cfg_attr(
    not(test),
    expect(dead_code, reason = "the calls that use it come next")
)]
mod refused;
mod settings;
#[cfg_attr(
    not(test),
    expect(dead_code, reason = "the calls that use it come next")
)]
mod sites;
#[cfg_attr(
    not(test),
    expect(dead_code, reason = "the calls that use it come next")
)]
mod tree;

use std::{
    io::{self, BufRead as _, Write as _},
    path::Path,
    process::ExitCode,
};

use jarvis_agent::{notes, setup::classes, webprompt};
use jarvis_operations::{Ask, Front, Operation, offered, web::catalogue};
use jarvis_services::{Mode, Place, Strata};
use jarvis_settings::folders::Folders;
use jarvis_tools_guides::Library;
use serde_json::{Map, Value, json};

use self::settings::First;

/// The user's folder.
const WORKSPACE: &str = "/workspace";
/// The engine's tools that do what a guide asks of these.
const GUIDED: [&str; 2] = ["read_file", "write_file"];

/// What a request's tools are run with.
struct Profile {
    place: Place,
    values: Map<String, Value>,
    tools: Vec<Operation>,
}

impl Profile {
    /// Reads the profile. An error says in a few words what of it cannot be used.
    fn of(first: &First, folders: &Folders) -> Result<Self, String> {
        let place = Place::of_web(folders).ok_or("a folder's name is no text")?;
        let values = place.settings().map_err(|refused| refused.0)?.values;
        let shipped = jarvis_settings::parse("", folders).map_err(|refused| refused.said)?;
        let plugins = shipped.values["plugins"].clone();
        let values = settings::under(first, values, plugins, &place);
        let there = settings::there(first, &values, &place);
        let there = there.ok_or("the settings of [files] cannot be used")?;
        classes(&values, &there)?;
        let tools = offered(&Ask::of(Front::Web, false, &values, &there))?;
        Ok(Self {
            place,
            values,
            tools,
        })
    }

    /// What the server gives the engine: the instructions and the tools.
    fn described(&self, first: &First) -> Option<Value> {
        let classes = &self.values["boundaries"]["classes"];
        let elsewhere = GUIDED.into_iter().filter(|tool| classes[*tool] != "deny");
        let elsewhere: Vec<_> = elsewhere.collect();
        // The engine has file tools of its own, with other names and arguments.
        let files = |tool: &&Operation| !FILE_TOOLS.contains(&&*tool.name);
        let told: Vec<_> = self.tools.iter().filter(files).cloned().collect();
        let strata = Strata::read(&self.values, Mode::Normal)?;
        let asks = webprompt::Asks {
            values: &self.values,
            tools: &told,
            elsewhere: &elsewhere,
            guides: &Library::of_web(),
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
        Some(described)
    }
}

const FILE_TOOLS: [&str; 4] = ["list_dir", "read_file", "search_files", "write_file"];

/// Serves one request's tools.
pub fn serve() -> ExitCode {
    let mut lines = io::stdin().lock().lines();
    let first = lines.next().and_then(Result::ok).unwrap_or_default();
    let ready = serde_json::from_str::<First>(&first)
        .map_err(|error| error.to_string())
        .and_then(|first| {
            let folders = Folders::of_user().ok_or("there is no home folder")?;
            let profile = Profile::of(&first, &folders)?;
            Ok(profile.described(&first))
        });
    match ready {
        Ok(ready) => {
            let _ = writeln!(io::stdout(), "{}", json!({"ready": ready}));
            ExitCode::SUCCESS
        }
        Err(why) => {
            eprintln!("{why}");
            ExitCode::FAILURE
        }
    }
}
