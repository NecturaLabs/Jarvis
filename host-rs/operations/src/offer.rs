//! Who is offered which tool, under these settings and with what is there on this computer.

use std::collections::BTreeSet;

use jarvis_tools_guides::shelf::Shelf;
use serde::Deserialize;
use serde_json::{Map, Value};

use crate::{
    contract::{DEFINED, Defined, INDEX, elsewhere, may_be_named},
    given::{given, of_spotify},
    groups::groups,
    operation::Operation,
    reading::Given,
};

/// A program that a person asks Jarvis through.
#[derive(Clone, Copy, Debug, Deserialize, Hash, PartialEq, Eq)]
#[serde(rename_all = "kebab-case")]
pub enum Front {
    /// The voice service.
    Voice,
    /// One request in a terminal: `jarvisctl -p`.
    Ask,
    SpeechTest,
    /// An editor.
    Acp,
    /// Jarvis Web, for its owner and its testers alike.
    Web,
}

impl Front {
    /// As the contracts and the records name it.
    pub fn name(self) -> &'static str {
        match self {
            Self::Voice => "voice",
            Self::Ask => "ask",
            Self::SpeechTest => "speech-test",
            Self::Acp => "acp",
            Self::Web => "web",
        }
    }

    pub fn channel(self) -> Channel {
        INDEX.fronts[&self]
    }
}

/// How a front talks, which decides its limits and what it can show.
#[derive(Clone, Copy, Debug, Deserialize, Hash, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Channel {
    Voice,
    Chat,
}

/// What is there on this computer, as whoever runs the tools found it.
#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default)]
#[expect(clippy::struct_excessive_bools, reason = "each is there or not")]
pub struct There {
    /// The program that the browser tools drive.
    pub browser: bool,
    /// What closes off a command of coding mode.
    pub bwrap: bool,
    /// What reads a PDF.
    pub pdf: bool,
    /// Whether `pc_stats` can ask the drives how they are.
    pub disk_health: bool,
    /// The folder Jarvis keeps its files in, as the user says it (`~/Jarvis`), if there is one.
    pub workspace: Option<String>,
    /// Whether the file tools see that folder and nothing else, as in a sandbox.
    pub only_workspace: bool,
    /// Whether they open files of keys and logins, too, as in a web chat, whose files are its user's.
    pub opens_every_name: bool,
    pub guides: Shelf,
    /// Those of Jarvis's own files that may be read, by name.
    pub own_files: Vec<String>,
    /// The model of coding mode as people see it. Empty where changing the mode loads none.
    pub coding_title: String,
    /// Whether the mode can be changed here.
    pub can_switch: bool,
    /// Whether that loads another model.
    pub switch_loads: bool,
    /// How long one command of the web's shell may run.
    pub web_shell_s: u64,
    pub voice: Voice,
}

/// What only a voice service that runs has.
#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default)]
#[expect(clippy::struct_excessive_bools, reason = "each is there or not")]
pub struct Voice {
    /// The user can say that PC audio may ask.
    pub authority: bool,
    /// How many of the last seconds of PC audio it keeps.
    pub recalls_s: u64,
    pub records: bool,
    pub speaks: bool,
    pub watches: bool,
}

/// Whose tools are asked for.
#[derive(Clone, Debug)]
pub struct Ask<'a> {
    /// Without one it is every tool a channel can have, whichever front uses it.
    pub front: Option<Front>,
    pub channel: Channel,
    pub coding: bool,
    /// Every setting by section, as `jarvis_settings` reads them.
    pub settings: &'a Map<String, Value>,
    pub there: &'a There,
    /// The tools that are switched off.
    pub off: BTreeSet<String>,
}

impl<'a> Ask<'a> {
    /// What `front` is offered, without the tools that the settings switch off.
    pub fn of(
        front: Front,
        coding: bool,
        settings: &'a Map<String, Value>,
        there: &'a There,
    ) -> Self {
        let mut ask = Self::of_channel(front.channel(), coding, settings, there);
        ask.front = Some(front);
        let classes = settings["boundaries"]["classes"].as_object();
        let denied = classes
            .into_iter()
            .flatten()
            .filter(|(_, class)| *class == "deny");
        ask.off.extend(denied.map(|(name, _)| name.clone()));
        if coding {
            let off = settings["coding"]["tools_off"]
                .as_array()
                .into_iter()
                .flatten();
            ask.off
                .extend(off.filter_map(Value::as_str).map(str::to_owned));
        }
        ask
    }

    /// Every tool that a channel can have, also those that are switched off.
    pub fn of_channel(
        channel: Channel,
        coding: bool,
        settings: &'a Map<String, Value>,
        there: &'a There,
    ) -> Self {
        Self {
            front: None,
            channel,
            coding,
            settings,
            there,
            off: BTreeSet::new(),
        }
    }

    pub(crate) fn is_web(&self) -> bool {
        self.front == Some(Front::Web)
    }

    pub(crate) fn by_voice(&self) -> bool {
        self.channel == Channel::Voice
    }

    pub(crate) fn setting(&self, section: &str, name: &str) -> &'a Value {
        &self.settings[section][name]
    }

    fn is_on(&self, section: &str, name: &str) -> bool {
        self.setting(section, name) == true
    }

    /// Whether one of the `flags` of `index.json` holds.
    fn holds(&self, flag: &str, limits: &Limits) -> bool {
        let (there, coding) = (self.there, &self.settings["coding"]);
        let has = |tool: &str| !self.off.contains(tool);
        match flag {
            "acts" => !self.is_web() || has("browser_preview"),
            "authority" => there.voice.authority && self.is_on("audio", "listen_to_pc"),
            "browser" => there.browser && limits.browses,
            "coding_shell" => {
                self.coding && !self.is_web() && there.bwrap && coding["shell"]["enabled"] == true
            }
            "documents" => has("read_file") && has("write_file"),
            "keeps" => coding["shell"]["max_background"].as_u64() > Some(0),
            "listen_to_pc" => self.is_on("audio", "listen_to_pc"),
            "os_guides" => !there.guides.files(self.by_voice(), self.coding).is_empty(),
            "own_files" => !there.own_files.is_empty(),
            "pdf" => there.pdf && has("run_command"),
            "preview" => self.coding || self.is_web(),
            "programs" => {
                let named = self.setting("apps", "programs").as_object();
                self.is_on("apps", "installed") || named.is_some_and(|named| !named.is_empty())
            }
            "raises" => !limits.raised.is_empty(),
            "recording" => there.voice.records,
            "routed" => limits.is_routed,
            "shell" => self.is_on("shell", "enabled"),
            "skills" => !there.guides.guides.is_empty(),
            "spotify" => self.setting("spotify", "client_id") != "",
            "switches" => {
                let section = if self.by_voice() { "voice" } else { "chat" };
                there.can_switch && coding[section]["auto"] == true
            }
            "transcripts" => self.is_on("privacy", "transcripts"),
            "voice_control" => there.voice.speaks,
            "watching" => there.voice.watches,
            "workspace" => there.workspace.is_some(),
            _ => unreachable!("a test finds a flag that is not known here"),
        }
    }
}

/// Those of a channel's limits that the tools say something of.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Limits {
    /// Letters of a result that the model gets.
    pub tool_text_chars: usize,
    pub reply_tokens: usize,
    /// The efforts the model may raise its own to, least first.
    pub raised: Vec<String>,
    /// Whether the tools are offered by group.
    pub is_routed: bool,
    browses: bool,
}

impl Limits {
    /// The limits of a channel: its section of the settings, and in coding mode that mode's over it.
    pub fn of(settings: &Map<String, Value>, channel: Channel, coding: bool) -> Self {
        let (usual, own) = match channel {
            Channel::Voice => (&settings["agent"], &settings["coding"]["voice"]),
            Channel::Chat => (&settings["chat"], &settings["coding"]["chat"]),
        };
        let of = |name: &str| {
            let own = own.get(name).filter(|own| coding && !own.is_null());
            own.unwrap_or(&usual[name])
        };
        let count = |name| usize::try_from(of(name).as_u64().unwrap_or(0)).unwrap_or(usize::MAX);
        let efforts = elsewhere("choices.effort").and_then(Value::as_object);
        let efforts: Vec<_> = efforts.into_iter().flat_map(Map::keys).collect();
        let at = |name| {
            efforts
                .iter()
                .position(|effort| *effort == of(name))
                .unwrap_or(0)
        };
        let above = at("thinking") + 1..=at("thinking_max");
        let raised = efforts.get(above).unwrap_or_default();
        Self {
            tool_text_chars: count("tool_text_chars"),
            reply_tokens: count("reply_tokens"),
            raised: raised.iter().map(ToString::to_string).collect(),
            is_routed: of("tools") == "routed",
            browses: of("browser") == true,
        }
    }
}

/// Each way a channel's tools are offered: the voice, the chat, and the chat in coding mode.
pub const VIEWS: [(Channel, bool); 3] = [
    (Channel::Voice, false),
    (Channel::Chat, false),
    (Channel::Chat, true),
];

/// The names in `[boundaries.classes]` that are no tool's, sorted. An error is that of `offered`.
pub fn unknown_classes(
    settings: &Map<String, Value>,
    there: &There,
) -> Result<Vec<String>, String> {
    let classes = settings["boundaries"]["classes"].as_object();
    let named = classes.into_iter().flat_map(Map::keys);
    let mut named: BTreeSet<_> = named.filter(|name| !may_be_named(name)).cloned().collect();
    for (channel, coding) in VIEWS {
        if named.is_empty() {
            break;
        }
        for tool in offered(&Ask::of_channel(channel, coding, settings, there))? {
            named.remove(&tool.name);
        }
    }
    Ok(named.into_iter().collect())
}

/// One tool of Spotify under `setting` (`[spotify]`), for whoever offers nothing else, or nothing when
/// there is none of that name.
pub fn of_music(name: &str, setting: &Map<String, Value>) -> Option<Operation> {
    let mut defined = DEFINED.iter();
    let one = defined.find(|one| one.name == name && name.starts_with("spotify_"))?;
    Operation::of(one, &of_spotify(name, setting)).ok()
}

/// One tool of Jarvis Web that is the same under every setting, in its words, or nothing when there is
/// none of that name.
pub fn of_web(name: &str) -> Option<Operation> {
    let one = DEFINED.iter().find(|one| one.name == name)?;
    Some(Operation::of(one, &Given::new()).ok()?.for_web())
}

/// The tools of `ask`, in the order in which the model gets them, in the words of its front. An error
/// is a definition whose open places nobody fills, which a test finds.
pub fn offered(ask: &Ask<'_>) -> Result<Vec<Operation>, String> {
    let limits = Limits::of(ask.settings, ask.channel, ask.coding);
    let flag = |name: &str| ask.holds(name, &limits);
    let is_offered = |one: &&Defined| {
        !ask.off.contains(one.tool()) && one.rule.holds(ask.front, ask.channel, &flag)
    };
    let defined: Vec<_> = DEFINED.iter().filter(is_offered).collect();
    let has = |tool: &str| defined.iter().any(|one| one.tool() == tool);
    let mut tools: Vec<Operation> = Vec::new();
    let mut asks = None;
    for one in &defined {
        if one.name == "use_tools" {
            asks = Some((tools.len(), one));
            continue;
        }
        let given = given(one.name, ask, &limits, &has);
        if one.name == "read_skill" && given["names"] == Value::Array(Vec::new()) {
            continue;
        }
        let tool = Operation::of(one, &given).map_err(|lacks| format!("{}: {lacks}", one.name))?;
        tools.push(if ask.is_web() { tool.for_web() } else { tool });
    }
    if let Some((at, one)) = asks {
        let groups: Vec<_> = groups(&tools)
            .iter()
            .map(|group| Value::from(group.name))
            .collect();
        let most = groups.len().max(1);
        let mut given = Map::new();
        given.insert("groups".into(), groups.into());
        given.insert("most".into(), most.into());
        let tool = Operation::of(one, &given).map_err(|lacks| format!("{}: {lacks}", one.name))?;
        tools.insert(at, if ask.is_web() { tool.for_web() } else { tool });
    }
    Ok(tools)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Python offers the same (`tests/test_operation_cases.py`).
    #[test]
    fn a_front_is_offered_what_the_cases_say() {
        #[derive(Deserialize)]
        struct Case {
            front: Option<Front>,
            channel: Channel,
            off: Vec<String>,
            has: Vec<String>,
            lacks: Vec<String>,
        }
        for case in crate::cases()["offered"].as_array().unwrap() {
            let case = Case::deserialize(case).unwrap();
            let flag = |name: &str| !case.off.iter().any(|off| off == name);
            let offered = DEFINED.iter();
            let offered = offered.filter(|one| one.rule.holds(case.front, case.channel, &flag));
            let asked = |tool: &&str| case.has.iter().chain(&case.lacks).any(|one| one == tool);
            let offered: Vec<_> = offered.map(Defined::tool).filter(asked).collect();
            assert_eq!(offered, case.has, "{:?}", case.front);
        }
    }

    #[test]
    fn every_flag_is_known_here() {
        let folders = jarvis_settings::folders::Folders {
            home: "/home/someone".into(),
            config: "/home/someone/.config".into(),
            state: "/home/someone/.local/state".into(),
            data: "/home/someone/.local/share".into(),
        };
        let settings = jarvis_settings::parse("", &folders).unwrap().values;
        let there = There::default();
        let ask = Ask::of(Front::Voice, false, &settings, &there);
        let limits = Limits::of(&settings, Channel::Voice, false);
        for flag in INDEX.flags.keys() {
            ask.holds(flag, &limits);
        }
    }
}
