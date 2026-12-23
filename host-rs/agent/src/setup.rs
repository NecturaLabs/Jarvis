//! What a request of one front works with in one mode: its settings, its limits, its tools and the
//! prompt that tells the model of them (`jarvis_host/app.py`, `setup`). All of it waits for the disk.

use std::path::Path;

use jarvis_operations::{
    Ask, Channel, Front, Operation, There, always_offered, offered, pc, unknown_classes,
};
use jarvis_services::{Mode, Place, Role, Strata, keys, reads_pictures, said, said_of, workspace};
use jarvis_tools_guides::Library;
use jarvis_tools_pc::boundary::{Boundary, Opened};
use serde::Deserialize as _;
use serde_json::{Map, Value};

use crate::{limits::Limits, mode, prompt::Asks};

/// Where the plugins are below `data_dir`.
const PLUGINS: &str = "plugins";

pub struct Setup {
    pub front: Front,
    pub mode: Mode,
    /// The settings as the mode has them.
    pub values: Map<String, Value>,
    pub strata: Strata,
    pub limits: Limits,
    pub tools: Vec<Operation>,
    /// Where the tools may read and write.
    pub boundary: Boundary,
    /// Whether the model can be shown pictures.
    pub sees: bool,
    pub prompt: String,
}

/// Says what `[boundaries.classes]` names that is no tool, or none that can be switched off.
fn classes(settings: &Map<String, Value>, there: &There) -> Result<(), String> {
    let refused = |name: &str, names: &[String]| {
        let wrong = (!names.is_empty()).then(|| said_of(name, &[("names", names.join(", "))]));
        wrong.map_or(Ok(()), Err)
    };
    refused("classes_unknown", &unknown_classes(settings, there)?)?;
    let off = Ask::of(Front::Ask, false, settings, there).off;
    let needed: Vec<_> = off
        .into_iter()
        .filter(|name| always_offered(name))
        .collect();
    refused("classes_needed", &needed)
}

/// The key of the model's server. An error says what is wrong with it, and what helps.
pub fn key(strata: &Strata, place: &Place) -> Result<String, String> {
    if strata.mode == Role::Backend {
        return Err(said("serves_only"));
    }
    let path = ("path", strata.key_file(place));
    match keys::read(strata, place) {
        Ok(Some(key)) => Ok(key),
        Ok(None) => {
            let far = if strata.mode == Role::Remote {
                " --remote <url>"
            } else {
                ""
            };
            let command = ("command", format!("jarvisctl setup{far}"));
            Err(said_of("no_api_key", &[path, command]))
        }
        Err(_) => Err(said_of("key_unread", &[path])),
    }
}

impl Setup {
    /// Of these settings, as they were read. One that `stays` keeps its mode, whatever mode the
    /// user's requests are in, and never changes what the server serves. An error says in a few words what of them cannot be used.
    pub fn of(
        front: Front,
        mode: Mode,
        stays: bool,
        settings: &Map<String, Value>,
        place: &Place,
        version: &str,
    ) -> Result<Self, String> {
        let is_coding = mode == Mode::Coding;
        let mut values = if is_coding {
            mode::coding(settings)
        } else {
            settings.clone()
        };
        // Without a model of its own, a mode that stays asks the server as it is.
        let served = if stays && !mode::has_own_model(settings) {
            values["strata"] = settings["strata"].clone();
            Mode::Normal
        } else {
            mode
        };
        let lacks = |what: &str| format!("the settings of {what} cannot be used");
        let strata = Strata::read(settings, served).ok_or_else(|| lacks("[strata]"))?;
        let boundary = pc::boundary(&values, place, true).ok_or_else(|| lacks("[files]"))?;
        let there = There::of_pc(&values, place, &boundary).ok_or_else(|| lacks("the tools"))?;
        let there = There {
            // The second profile shares the model server and never changes what it serves.
            can_switch: !place.sandbox && !stays,
            ..there
        };
        classes(settings, &there)?;
        let tools = offered(&Ask::of(front, is_coding, &values, &there))?;
        let own = Path::new(&place.config).join("skills");
        let data = Path::new(values["data_dir"].as_str().unwrap_or_default());
        let guides = Library::of_desktop(&own, &data.join(PLUGINS), values["plugins"].clone());
        let guides = guides.ok_or_else(|| lacks("[plugins]"))?;
        let opened = Opened::deserialize(&values["files"]).map_err(|error| error.to_string())?;
        let opened = if place.sandbox {
            opened.in_sandbox()
        } else {
            opened
        };
        let is_there = workspace::trouble(&opened.workspace(place.home()), false).is_none();
        let prompt = Asks {
            front,
            coding: is_coding,
            values: &values,
            strata: &strata,
            tools: &tools,
            guides: &guides,
            workspace: is_there.then_some(&*opened.workspace),
            is_sandbox: place.sandbox,
            version,
        };
        let prompt = prompt.prompt();
        let channel = match front.channel() {
            Channel::Voice => "agent",
            Channel::Chat => "chat",
        };
        let empty = Map::new();
        let section = values[channel].as_object().unwrap_or(&empty);
        Ok(Self {
            front,
            mode,
            limits: Limits::of(section, strata.context),
            sees: reads_pictures(&strata),
            strata,
            tools,
            boundary,
            prompt,
            values,
        })
    }
}
