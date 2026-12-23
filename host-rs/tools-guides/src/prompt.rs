//! The list of guides in the system prompt. The model's kept cache holds these very bytes.

use serde::Deserialize;

use crate::{
    Kind,
    facts::{FACTS, say},
    omarchy,
};

/// What the prompt is for, and what may be listed in it.
#[derive(Deserialize)]
pub struct Args {
    pub(crate) guides: Vec<Listed>,
    pub(crate) omarchy: Vec<omarchy::Guide>,
    pub(crate) web: bool,
    pub(crate) channel: String,
    pub(crate) coding: bool,
    /// The tools the model has. Without them every guide counts as usable.
    pub(crate) offered: Option<Vec<String>>,
    /// Whether the model can read a guide at all.
    pub(crate) reads: bool,
    /// The guides whose whole text is in this prompt.
    pub(crate) always_on: Vec<String>,
}

#[derive(Deserialize)]
pub(crate) struct Listed {
    name: String,
    description: String,
    kind: Kind,
    requires: Vec<String>,
}

impl Listed {
    pub(crate) fn of(guide: &crate::Guide) -> Self {
        Self {
            name: guide.name.clone(),
            description: guide.description.clone(),
            kind: guide.kind,
            requires: guide.requires.clone(),
        }
    }
}

pub fn section(args: &Args) -> String {
    let is_usable = |guide: &&Listed| {
        let offered = args.offered.as_ref();
        args.reads
            && offered
                .is_none_or(|offered| guide.requires.iter().all(|tool| offered.contains(tool)))
            && !args.always_on.contains(&guide.name)
    };
    let guides: Vec<&Listed> = args.guides.iter().filter(is_usable).collect();
    if args.web {
        return web(&guides);
    }
    let by_voice = args.channel == "voice";
    let omarchy = args.omarchy.iter();
    let omarchy = omarchy.filter(|guide| omarchy::is_offered(&guide.name, by_voice, args.coding));
    let lines = omarchy.map(|guide| line(&guide.name, "", &guide.summary()));
    desktop(&guides) + &omarchy_section(&lines.collect::<Vec<_>>())
}

fn line(name: &str, whose: &str, about: &str) -> String {
    format!("  - {name}{whose}: {about}")
}

fn desktop(guides: &[&Listed]) -> String {
    if guides.is_empty() {
        return String::new();
    }
    let lines = guides.iter().map(|guide| {
        let whose = match guide.kind {
            Kind::Shipped => "",
            Kind::Own => " (yours)",
            Kind::Plugin => " (third-party)",
        };
        line(&guide.name, whose, &guide.description)
    });
    let lines = lines.collect::<Vec<_>>().join("\n");
    let third = if guides.iter().any(|guide| guide.kind == Kind::Plugin) {
        say("prompt", "third", &[])
    } else {
        String::new()
    };
    say("prompt", "skills", &[("third", &third), ("lines", &lines)])
}

fn omarchy_section(lines: &[String]) -> String {
    if lines.is_empty() {
        return String::new();
    }
    say("prompt", "omarchy", &[("lines", &lines.join("\n"))])
}

fn web(guides: &[&Listed]) -> String {
    if guides.is_empty() {
        return String::new();
    }
    let says = |what| say("prompt", what, &[]);
    let has = |name: &str| guides.iter().any(|guide| guide.name == name);
    let mut lines = vec![says("web")];
    lines.extend(guides.iter().map(|guide| {
        let purpose = FACTS.web.purposes.get(&guide.name);
        let about = purpose.unwrap_or(&guide.description);
        line(&format!("read_skill {}", guide.name), "", about)
    }));
    let mut discovery = String::new();
    if has("security-guidance") {
        discovery = says("web_discovery");
        if has("coding-workspace") {
            lines.push(says("web_code_and_security"));
        }
        if has("frontend-design") {
            lines.push(says("web_design_and_security"));
        }
    }
    lines.push(say("prompt", "web_skip", &[("discovery", &discovery)]));
    lines.join("\n")
}
