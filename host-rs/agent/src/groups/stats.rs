//! `pc_stats` (`pc/stats.py`): the figures of the PC, which the toolbox reads and words.

use std::{env, time::Duration, time::UNIX_EPOCH};

use rustix::{
    param::{clock_ticks_per_second, page_size},
    process::getuid,
};
use serde_json::{Value, json};

use super::listed::FACTS;
use crate::tool::{Asked, Desk, Done, Failed, Group, How, Nobody};

const NAME: &str = "pc_stats";
/// The toolbox keeps nothing between two of these calls.
const SESSION: &str = "processes";
const WITHIN: Duration = Duration::from_secs(10);

pub struct Stats;

impl Group for Stats {
    fn has(&self, tool: &str) -> bool {
        tool == NAME
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let desk = asked.desk;
        let mut setting = place(desk);
        setting["system"] = "/sys".into();
        setting["mounts"] = "/proc/self/mountinfo".into();
        setting["disks"] = json!([["~", desk.place.home()], ["/", "/"]]);
        setting["threads"] = desk.place.processors.into();
        setting["unit"] = desk.values["weather"]["temperature_unit"].clone();
        let args = Value::Object(asked.args.clone());
        let said = desk.ask(NAME, args, setting, WITHIN, SESSION, Nobody);
        let missing = FACTS["said"]["stats"]["missing"]
            .as_str()
            .unwrap_or_default();
        let done = &said.read(missing)?["done"];
        let (Some(text), Some(spoken), Some(written), Some(outside)) = (
            done["text"].as_str(),
            done["spoken"].as_str(),
            done["written"].as_str(),
            done["outside"].as_bool(),
        ) else {
            return Err(Failed::new(How::Failed, missing));
        };
        Ok(Done {
            // It names programs or drives, in their own words.
            origin: if outside { "process" } else { crate::tool::OWN }.into(),
            spoken: spoken.into(),
            written: written.into(),
            ..Done::of(text)
        })
    }
}

/// What the tools for processes must know of this PC.
pub fn place(desk: &Desk) -> Value {
    json!({
        "processes": "/proc",
        "user": getuid().as_raw(),
        "own": std::process::id(),
        "now": UNIX_EPOCH.elapsed().unwrap_or_default().as_secs_f64(),
        "ticks": clock_ticks_per_second(),
        "page": page_size(),
        "processors": desk.place.processors.max(1),
        "socket": hyprland(),
        "entries": entries(desk),
    })
}

/// Hyprland's socket, or nothing outside of it.
pub fn hyprland() -> Option<String> {
    let given = |name: &str| env::var(name).ok().filter(|value| !value.is_empty());
    let (runtime, session) = (
        given("XDG_RUNTIME_DIR")?,
        given("HYPRLAND_INSTANCE_SIGNATURE")?,
    );
    let is_name = !session.contains('/') && session != "." && session != "..";
    is_name.then(|| format!("{runtime}/hypr/{session}/.socket.sock"))
}

/// The folders of desktop entries, the user's own first.
pub fn entries(desk: &Desk) -> Vec<String> {
    let shared = env::var("XDG_DATA_DIRS")
        .ok()
        .filter(|dirs| !dirs.is_empty());
    let shared = shared.unwrap_or_else(|| "/usr/local/share:/usr/share".into());
    let shared = shared.split(':').filter(|folder| !folder.is_empty());
    let own = desk.place.data_home.as_str();
    let folders = std::iter::once(own).chain(shared);
    folders
        .map(|folder| format!("{folder}/applications"))
        .collect()
}
