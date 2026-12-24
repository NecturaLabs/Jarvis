//! The system prompt of a program on the PC (`jarvis_host/app.py`, `system_prompt`). The model's
//! server keeps what it read of it, so it must be the same bytes from every program and each time.

use std::collections::{BTreeSet, HashMap};

use jarvis_contracts::TEXTS;
use jarvis_operations::{Channel, Front, Operation, core, groups, part};
use jarvis_program::words::fill;
use jarvis_services::{Role, Strata, read_run_config, reads_pictures};
use jarvis_settings::words::strip;
use jarvis_tools_guides::{Library, Listed};
use serde_json::{Map, Value};

use crate::said::{SAID, template};

macro_rules! prompts {
    ($($name:literal)*) => {
        [$(($name, include_str!(concat!("../../../contracts/prompts/", $name, ".md")))),*]
    };
}

const TEMPLATES: [(&str, &str); 10] = prompts!(
    "core" "voice" "chat" "coding" "chat-concise" "chat-normal" "chat-verbose"
    "core-web" "chat-web" "coding-web"
);
/// How many words a token of a reply holds, cautiously counted.
const TOKENS_IN_A_WORD: u64 = 2;

/// Who asks, how, and with what.
pub struct Asks<'a> {
    pub front: Front,
    pub coding: bool,
    /// The settings as its mode has them, and what of them the model server goes by.
    pub values: &'a Map<String, Value>,
    pub strata: &'a Strata,
    /// The tools it is offered.
    pub tools: &'a [Operation],
    pub guides: &'a Library,
    /// Jarvis's own folder as the user wrote it, if it can be used.
    pub workspace: Option<&'a str>,
    pub is_sandbox: bool,
    /// The version of the Jarvis that is installed.
    pub version: &'a str,
}

pub(crate) fn told(name: &str) -> &'static str {
    let found = TEMPLATES.iter().find(|(known, _)| *known == name);
    found.map_or("", |(_, text)| text)
}

pub(crate) fn text<'a>(section: &'a Value, name: &str) -> &'a str {
    section[name].as_str().unwrap_or_default()
}

/// Without the lines whose tools are not offered. One that begins `- [[tool,other]] ` stands, without
/// that mark, while all of these are; the lines indented below it go with it.
pub(crate) fn offered_lines(template: &str, offered: &BTreeSet<&str>) -> String {
    let mut lines = Vec::new();
    let mut is_dropped = false;
    for line in template.split('\n') {
        if is_dropped && line.starts_with("  ") {
            continue;
        }
        is_dropped = false;
        let marked = line
            .strip_prefix("- [[")
            .and_then(|rest| rest.split_once("]] "));
        let is_name = |c: char| c.is_ascii_lowercase() || matches!(c, '_' | ',');
        match marked.filter(|(tools, _)| !tools.is_empty() && tools.chars().all(is_name)) {
            Some((tools, _)) if !tools.split(',').all(|tool| offered.contains(tool)) => {
                is_dropped = true;
            }
            Some((_, rest)) => lines.push(format!("- {rest}")),
            None => lines.push(line.to_owned()),
        }
    }
    lines.join("\n")
}

/// What the model can do, in one sentence that names only what it is offered.
fn abilities(offered: &BTreeSet<&str>) -> String {
    let said = &SAID.abilities;
    let can = said
        .desktop
        .iter()
        .filter(|(tool, _)| offered.contains(&**tool));
    let can: Vec<_> = can.map(|(_, what)| what.as_str()).collect();
    let listed = match &*can {
        [] => said.always.clone(),
        can => format!("{} and {}", can.join(", "), said.always),
    };
    fill(&said.said, &[("listed", &listed)])
}

/// Each group of tools with what it is for, where the model asks for them by group.
fn toolbox(tools: &[Operation], offered: &BTreeSet<&str>) -> String {
    let groups = groups(tools);
    if groups.is_empty() || !offered.contains("use_tools") {
        return String::new();
    }
    let said = &SAID.toolbox;
    let line = |group: &jarvis_operations::Group| {
        let tools = group.tools.join(", ");
        fill(
            &said["group"],
            &[
                ("name", group.name),
                ("summary", &group.summary),
                ("tools", &tools),
            ],
        )
    };
    let lines: Vec<_> = groups.iter().map(line).collect();
    let core: Vec<_> = core(tools).collect();
    let skills = core.contains(&"read_skill").then_some(&*said["skills"]);
    let guides = offered.contains("os_skill").then_some(&*said["guides"]);
    let reading: Vec<_> = skills.into_iter().chain(guides).collect();
    let read = match &*reading {
        [] => String::new(),
        reading => format!(" {}.", reading.join("; ")),
    };
    let with = [
        ("core", &*core.join(", ")),
        ("read", &read),
        ("lines", &lines.join("\n")),
    ];
    fill(&said["said"], &with)
}

fn identity(persona: &Value) -> String {
    let said = &SAID.persona;
    let what = strip(text(persona, "personality")).trim_end_matches('.');
    let sentence = if what.is_empty() {
        &said.name
    } else {
        &said.identity
    };
    fill(sentence, &[("name", text(persona, "name")), ("what", what)])
}

/// How Jarvis comes across, and what it calls the user.
fn persona(persona: &Value) -> String {
    let said = &SAID.persona;
    let traits = persona["traits"].as_array().into_iter().flatten();
    // The older setting `tone` is one more of them.
    let tone = strip(text(persona, "tone")).trim_end_matches('.');
    let traits = traits
        .filter_map(Value::as_str)
        .chain(Some(tone).filter(|tone| !tone.is_empty()));
    let traits: Vec<_> = traits.collect();
    let mut lines = Vec::new();
    if !traits.is_empty() {
        lines.push(fill(&said.traits, &[("traits", &traits.join("; "))]));
    }
    let address = text(persona, "address");
    if !address.is_empty() {
        lines.push(fill(
            &said.address,
            &[("person", "owner"), ("address", address)],
        ));
    }
    if !lines.is_empty() {
        lines.push(said.last.clone());
    }
    lines.join("\n")
}

/// How to write a number of four or more digits. A voice would read what stands between two groups as
/// the end of a number, unless it is a comma.
pub(crate) fn numbers(separator: &str, channel: Channel) -> String {
    let said = &SAID.numbers;
    let is_misread = channel == Channel::Voice && matches!(separator, " " | "'");
    let mark = said.marks.get(separator).filter(|_| !is_misread);
    mark.map_or_else(
        || said.plain.clone(),
        |mark| {
            let [small, large] = ["1,488", "25,000"].map(|number| number.replace(',', separator));
            fill(
                &said.grouped,
                &[("mark", mark), ("small", &small), ("large", &large)],
            )
        },
    )
}

/// What the voice hears of the PC's own sound. The chat never hears it.
fn pc_audio(audio: &Value, channel: Channel) -> String {
    if channel == Channel::Chat {
        return String::new();
    }
    if audio["listen_to_pc"] != true {
        return SAID.pc_audio["off"].clone();
    }
    let heard = match &*pc_apps(audio) {
        [] => word("heard_all").to_owned(),
        [app] => fill(word("heard_one"), &[("apps", app)]),
        [first @ .., last] => {
            let listed = format!("{} and {last}", first.join(", "));
            fill(word("heard_some"), &[("apps", &listed)])
        }
    };
    fill(
        &SAID.pc_audio["on"],
        &[("heard", &heard), ("source", &pc_source(audio))],
    )
}

fn word(name: &str) -> &'static str {
    TEXTS.at("pc_audio").at(name).words()
}

/// The programs whose sound the voice hears, or none for all that the PC plays.
fn pc_apps(audio: &Value) -> Vec<&str> {
    let apps = audio["pc_audio_apps"].as_array().into_iter().flatten();
    let apps = apps.filter_map(Value::as_str).map(strip);
    apps.filter(|app| !app.is_empty()).collect()
}

/// Where PC audio is heard, without a guess at which program spoke.
pub(crate) fn pc_source(audio: &Value) -> String {
    match &*pc_apps(audio) {
        [] => word("speakers").into(),
        [app] => (*app).into(),
        apps => fill(word("apps"), &[("apps", &apps.join(", "))]),
    }
}

fn model(strata: &Strata) -> String {
    if strata.mode == Role::Remote {
        return SAID.model["remote"].clone();
    }
    let name = read_run_config(strata)
        .map(|run| run.name())
        .unwrap_or_default();
    match &*name {
        "" => SAID.model["local"].clone(),
        name => fill(&SAID.model["named"], &[("name", name)]),
    }
}

impl Asks<'_> {
    /// The whole prompt but for what changes from one request to the next.
    pub fn prompt(&self) -> String {
        let channel = self.front.channel();
        let (name, usual) = match channel {
            Channel::Voice => ("voice", "agent"),
            Channel::Chat => ("chat", "chat"),
        };
        let of = |section: &str| &self.values[section];
        let offered: BTreeSet<_> = self.tools.iter().map(|tool| tool.name.as_str()).collect();
        let reply_tokens = |section: &str| of(section)["reply_tokens"].as_u64().unwrap_or_default();
        let words = tens(reply_tokens("chat")).to_string();
        let format = told(&format!("chat-{}", text(of("chat"), "response_format")));
        let format = template(format.trim_end_matches('\n'), &[("words", &words)]);
        let guides = self.guides.prompt(Listed {
            channel: name,
            coding: self.coding,
            offered: offered.iter().map(ToString::to_string).collect(),
        });
        let front = match self.front {
            Front::Web => "web",
            _ => "other",
        };
        let sees = if reads_pictures(self.strata) {
            "seen"
        } else {
            "unseen"
        };
        let hears = if self.front == Front::Ask {
            "printed"
        } else {
            "aloud"
        };
        let workspace = |folder| fill(&SAID.workspace["desktop"], &[("folder", folder)]);
        let when = |is: bool, said: &str| if is { said.to_owned() } else { String::new() };
        let reply_tokens = usize::try_from(reply_tokens(usual)).unwrap_or(usize::MAX);
        let mut with: HashMap<&str, String> = SAID
            .rules
            .iter()
            .map(|(rule, said)| (rule.as_str(), said["desktop"].clone()))
            .collect();
        with.extend([
            (
                "site_check",
                when(offered.contains("browser_preview"), &SAID.site_check),
            ),
            (
                "shared_channels",
                when(of("channels")["shared"] == true, &SAID.shared_channels),
            ),
            ("sing_rule", SAID.sing.clone()),
            ("toolbox", toolbox(self.tools, &offered)),
            ("skills", guides.0),
            ("identity", identity(of("persona"))),
            ("persona", persona(of("persona"))),
            ("name", text(of("persona"), "name").to_owned()),
            ("version", self.version.to_owned()),
            ("context", self.strata.context.to_string()),
            ("model", model(self.strata)),
            ("words", words),
            (
                "numbers",
                numbers(text(of("format"), "thousands_separator"), channel),
            ),
            ("format", format),
            ("pc_audio", pc_audio(of("audio"), channel)),
            ("abilities", abilities(&offered)),
            ("pictures_seen", SAID.pictures[sees].clone()),
            ("hearing", SAID.hearing[hears].clone()),
            ("front_end", SAID.front_end[front].clone()),
            (
                "coding_channel",
                when(channel == Channel::Voice, &SAID.coding_by_voice),
            ),
            ("where", SAID.places[name].clone()),
            (
                "workspace",
                self.workspace.map(workspace).unwrap_or_default(),
            ),
            ("part_chars", part(reply_tokens).to_string()),
        ]);
        let with: Vec<_> = with
            .iter()
            .map(|(place, value)| (*place, value.as_str()))
            .collect();
        let coding = when(self.coding, told("coding"));
        let all = format!("{}\n{}{coding}", told("core"), told(name));
        let mut all = template(&offered_lines(&all, &offered), &with);
        all.push_str(&guides.1);
        let mode = if self.coding { "coding" } else { "normal" };
        let profile = if self.is_sandbox { "sandbox" } else { "live" };
        let whose = fill(&SAID.profile["desktop"], &[("profile", profile)]);
        let mode = fill(&SAID.profile["mode"], &[("mode", mode)]);
        all.push_str(&fill(
            &SAID.profile["said"],
            &[("where", &whose), ("mode", &mode)],
        ));
        let mut add = |kind: &str, text: &str| {
            let text = strip(text);
            if !text.is_empty() {
                all.push_str(&fill(&SAID.addendum[kind], &[("text", text)]));
            }
        };
        add("own", text(of("persona"), "addendum"));
        if self.coding {
            add("coding", text(of("coding"), "prompt"));
        }
        all
    }
}

/// How many words that many tokens hold, in tens. Half a ten goes to the even one.
pub(crate) fn tens(tokens: u64) -> u64 {
    let (tens, rest) = (
        tokens / (10 * TOKENS_IN_A_WORD),
        tokens % (10 * TOKENS_IN_A_WORD),
    );
    let is_up = rest > 10 || (rest == 10 && tens % 2 == 1);
    (tens + u64::from(is_up)) * 10
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_line_stands_only_with_all_of_its_tools() {
        let template =
            "- [[a,b]] one\n  more of it\n- two\n- [[a]] three\n  and more\n- [[A]] four";
        let lines = |offered: &[&str]| offered_lines(template, &offered.iter().copied().collect());
        assert_eq!(lines(&["a"]), "- two\n- three\n  and more\n- [[A]] four");
        assert_eq!(
            lines(&["a", "b"]),
            "- one\n  more of it\n- two\n- three\n  and more\n- [[A]] four"
        );
    }

    #[test]
    fn half_a_ten_of_words_goes_to_the_even_ten() {
        // As `round(tokens * 0.5, -1)` in Python.
        let words = [64, 1030, 2048, 50, 70, 30, 90].map(tens);
        assert_eq!(words, [30, 520, 1020, 20, 40, 20, 40]);
    }

    #[test]
    fn a_voice_writes_no_separator_that_it_would_misread() {
        let said = |mark, channel| numbers(mark, channel).contains("groups of three");
        assert!(said(",", Channel::Voice) && said(" ", Channel::Chat));
        assert!(
            !said(" ", Channel::Voice) && !said("'", Channel::Voice) && !said("", Channel::Chat)
        );
    }
}
