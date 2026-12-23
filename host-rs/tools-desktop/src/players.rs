//! `pc_media`: the PC's media players, through `playerctl`. Spotify has tools of its own, so it is left
//! alone unless the user means everything. A player is only ever named by its plain name, never by what
//! it plays: a browser's title is a web page's text.

use serde::{Deserialize, Serialize};

use crate::{
    control::{Trouble, ask, run},
    facts::say,
    failed::{Failed, Kind},
    going::Going,
    open::may_begin,
    run::Environment,
    text::strip,
};

/// The player that Jarvis drives through its own tools.
const OWN_TOOLS: &str = "spotify";
/// How many letters of a player's name are said.
const NAME: usize = 24;

#[derive(Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Action {
    Status,
    Play,
    Pause,
    Next,
    Previous,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Asked {
    action: Action,
    #[serde(default)]
    everything: bool,
    #[serde(default)]
    player: String,
    /// Whom it is for, as `check` gave them.
    players: Option<Vec<String>>,
}

#[derive(Debug, Serialize)]
pub struct Bound {
    players: Vec<String>,
}

/// What came of it, which is said as it is written.
#[derive(Debug, Serialize)]
pub struct Said {
    text: String,
    /// The text names a player, by its own word.
    outside: bool,
    acted: bool,
    /// Every player was told that should be.
    ok: bool,
}

pub struct Players<'a> {
    pub environment: &'a Environment,
    pub going: &'a Going<'a>,
}

impl Players<'_> {
    /// Whom a command is for: the first that fits, or every one that plays.
    pub fn check(&self, asked: &Asked) -> Result<Bound, Failed> {
        let wanted = strip(&asked.player).to_lowercase();
        let state = if asked.action == Action::Play {
            "Paused"
        } else {
            "Playing"
        };
        let mut players = self.open()?;
        players.retain(|(name, status)| {
            let own = first(name);
            status == state
                && (asked.everything || own != OWN_TOOLS)
                && (wanted.is_empty() || own.to_lowercase() == wanted)
        });
        if asked.action != Action::Pause || !asked.everything {
            players.truncate(1);
        }
        let players = players.into_iter().map(|(name, _)| name).collect();
        Ok(Bound { players })
    }

    pub fn call(&self, asked: &Asked) -> Result<Said, Failed> {
        if asked.action == Action::Status {
            return self.status();
        }
        let bound = match &asked.players {
            Some(players) => players.clone(),
            None => self.check(asked)?.players,
        };
        if bound.is_empty() {
            let named = if strip(&asked.player).is_empty() {
                "nothing"
            } else {
                "nobody"
            };
            let state = if asked.action == Action::Play {
                "paused"
            } else {
                "playing"
            };
            return Ok(Said {
                text: say("media", named, &[("state", state)]),
                outside: false,
                acted: false,
                ok: true,
            });
        }
        may_begin(self.going, "media")?;
        for (at, name) in bound.iter().enumerate() {
            let (told, left) = bound.split_at(at);
            if at > 0 && self.going.is_stopped() {
                let ended = say("media", "ended", &[]);
                return Ok(in_part(asked.action, told, &ended, left));
            }
            match self.tell(name, asked.action) {
                Ok(()) => {}
                Err(failed) if at == 0 || failed.kind == Kind::Uncertain => return Err(failed),
                Err(failed) => {
                    return Ok(in_part(asked.action, told, &failed.text, &left[1..]));
                }
            }
        }
        // It was sent and taken. What the player then did is not looked at.
        Ok(Said {
            text: told(asked.action, &bound),
            outside: true,
            acted: true,
            ok: true,
        })
    }

    fn tell(&self, name: &str, action: Action) -> Result<(), Failed> {
        let told = run("playerctl", &["-p", name, action.name()], self.environment);
        let with = [("name", &*plain(name))];
        told.map(drop).map_err(|trouble| match trouble {
            // A skip may have been done, and is never sent twice.
            Trouble::Late if matches!(action, Action::Next | Action::Previous) => {
                trouble.failed("media", true)
            }
            Trouble::Late => Failed::new(say("media", "silent", &with)).outside(""),
            _ => Failed::new(say("media", "not_taken", &with)).outside(""),
        })
    }

    fn status(&self) -> Result<Said, Failed> {
        let players = self.open()?;
        let mut parts: Vec<_> = players
            .iter()
            .map(|(name, status)| {
                let what = if status == UNKNOWN { "odd" } else { "is" };
                let with = [("name", &*plain(name)), ("status", &*status.to_lowercase())];
                say("media", what, &with)
            })
            .collect();
        let text = match parts.pop() {
            None => say("media", "none", &[]),
            Some(last) if parts.is_empty() => format!("{last}."),
            Some(last) => format!("{} and {last}.", parts.join(", ")),
        };
        Ok(Said {
            text,
            outside: true,
            acted: false,
            ok: true,
        })
    }

    /// Every player that is open, with what it says that it does. One that does not answer is left out.
    fn open(&self) -> Result<Vec<(String, String)>, Failed> {
        let ask = |args: &[&str]| ask("playerctl", args, self.environment, self.going);
        let listed = match ask(&["-l"]) {
            Err(Trouble::NoPlayers) => return Ok(Vec::new()),
            Err(Trouble::Late) => return Err(Failed::new(say("media", "unlisted", &[]))),
            listed => listed.map_err(|trouble| trouble.failed("media", false))?,
        };
        let names = listed.lines().map(strip).filter(|name| !name.is_empty());
        let asked = names.filter_map(|name| {
            let status = match ask(&["-p", name, "status"]) {
                Err(trouble @ Trouble::Stopped) => {
                    return Some(Err(trouble.failed("media", false)));
                }
                status => status.ok()?,
            };
            let status = strip(&status);
            let known = ["Playing", "Paused", "Stopped"].contains(&status);
            let status = if known { status } else { UNKNOWN };
            Some(Ok((name.to_owned(), status.to_owned())))
        });
        asked.collect()
    }
}

/// What a player does that says something else than it may.
const UNKNOWN: &str = "Unknown";

impl Action {
    fn name(self) -> &'static str {
        match self {
            Self::Status => "status",
            Self::Play => "play",
            Self::Pause => "pause",
            Self::Next => "next",
            Self::Previous => "previous",
        }
    }
}

/// That the players were told, which says nothing of what they then did.
fn told(action: Action, players: &[String]) -> String {
    say("media", action.name(), &[("names", &names(players))])
}

/// Which players were told before something ended it, and which were not.
fn in_part(action: Action, before: &[String], why: &str, left: &[String]) -> Said {
    let left = if left.is_empty() {
        String::new()
    } else {
        say("media", "left", &[("names", &names(left))])
    };
    let with = [
        ("done", &*told(action, before)),
        ("why", why),
        ("left", &left),
    ];
    Said {
        text: say("media", "in_part", &with),
        outside: true,
        acted: true,
        ok: false,
    }
}

/// How the players are said together, each name once.
pub fn names(players: &[String]) -> String {
    let mut names: Vec<_> = players.iter().map(|name| plain(name)).collect();
    let mut had = std::collections::BTreeSet::new();
    names.retain(|name| had.insert(name.clone()));
    names.join(" and ")
}

/// The word before the first dot: "firefox" of `firefox.instance_1_7`.
fn first(name: &str) -> &str {
    name.split('.').next().unwrap_or_default()
}

/// How a player is named. A program can call itself anything, so only a plain word is said.
fn plain(name: &str) -> String {
    let name = first(name);
    let is_plain = name.starts_with(|c: char| c.is_ascii_lowercase())
        && name.len() <= NAME
        && name.bytes().all(|byte| {
            byte.is_ascii_lowercase() || byte.is_ascii_digit() || b"_-".contains(&byte)
        });
    if is_plain {
        name.to_owned()
    } else {
        say("media", "a_player", &[])
    }
}
