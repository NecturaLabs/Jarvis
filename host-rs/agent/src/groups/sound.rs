//! The volume of the PC and its media players (`pc/volume.py`, `pc/media.py`). What the PC plays is heard by the
//! voice service alone (`pc/hearing.py`), so a request of a program says why it is not.

use jarvis_gate::Args;
use jarvis_tools_desktop::players::names;
use serde_json::{Value, json};

use super::desktop::{self, PROCESS, say};
use crate::tool::{Asked, Done, Failed, Group, How, OWN};

const VOLUME: &str = "pc_volume";
const MEDIA: &str = "pc_media";
const HEARS: &str = "pc_audio_listen";
/// What talks to the sound server and the media players needs to find them.
const SOUND: [&str; 5] = [
    "PATH",
    "XDG_RUNTIME_DIR",
    "PIPEWIRE_RUNTIME_DIR",
    "PIPEWIRE_REMOTE",
    "DBUS_SESSION_BUS_ADDRESS",
];

pub struct Sound;

fn text<'a>(value: &'a Value, name: &str) -> &'a str {
    value[name].as_str().unwrap_or_default()
}

fn setting() -> Value {
    json!({"environment": desktop::environment(&SOUND)})
}

/// Said of the sound server or the players when the toolbox did not even ask them.
fn missing(who: &str) -> String {
    let who = say("control", who, &[]);
    say("control", "missing", &[("who", &who)])
}

/// The one way a call changes the volume; none only reads it.
fn way(args: &Args) -> Result<Option<&'static str>, Failed> {
    let given = |way: &&str| args.contains_key(*way);
    let mut ways = ["percent", "delta", "mute"].into_iter().filter(given);
    let way = ways.next();
    match ways.next() {
        Some(_) => Err(Failed::new(How::Failed, say("volume", "one_way", &[]))),
        None => Ok(way),
    }
}

/// The call with what `check` found out, for the audit log and for the change itself.
fn bound(asked: &Asked<'_>, check: &str, about: Value, who: &str) -> Result<Args, Failed> {
    let found = desktop::look(asked, check, about, setting(), &missing(who))?;
    let mut args = asked.args.clone();
    args.extend(found.as_object().cloned().unwrap_or_default());
    Ok(args)
}

fn volume(asked: &Asked<'_>) -> Result<Done, Failed> {
    let (args, missing) = (asked.args, missing("sound"));
    let done = match way(args)? {
        None => desktop::look(asked, VOLUME, json!({}), setting(), &missing)?,
        Some(way) => {
            // A step leads to where it did when the call was bound.
            let name = if way == "delta" { "target" } else { way };
            let to = json!({name: args.get(name)});
            desktop::act(asked, VOLUME, to, setting(), &missing, OWN)?
        }
    };
    Ok(Done {
        spoken: text(&done, "spoken").into(),
        has_acted: done["acted"] == true,
        ..Done::of(text(&done, "text"))
    })
}

fn media(asked: &Asked<'_>) -> Result<Done, Failed> {
    let (args, missing) = (json!(asked.args), missing("players"));
    let done = if args["action"] == "status" {
        desktop::look(asked, MEDIA, args, setting(), &missing)?
    } else {
        // The summary of the call has the players' names.
        desktop::act(asked, MEDIA, args, setting(), &missing, PROCESS)?
    };
    let (text, is_ok) = (text(&done, "text"), done["ok"] == true);
    // A player calls itself what it likes.
    let origin = if done["outside"] == true {
        PROCESS
    } else {
        OWN
    };
    Ok(Done {
        origin: origin.into(),
        is_ok,
        spoken: if is_ok { text.into() } else { String::new() },
        has_acted: done["acted"] == true,
        ..Done::of(text)
    })
}

/// Only the voice service hears what the PC plays. Who may not ask for it is told that first.
fn hear(asked: &Asked<'_>) -> Failed {
    let mut rule = desktop::owner_only(say("hearing", "action", &[]), None);
    rule.allow_scheduled = false;
    let request = &asked.moment.request;
    let is_anothers = request.foreign && !request.delegated || request.scheduled;
    let refused = rule.refuses(request, false).filter(|_| is_anothers);
    match refused {
        Some(why) => Failed::new(How::Refused, why),
        None => Failed::new(How::Failed, say("hearing", "no_service", &[])),
    }
}

/// What a change of the volume does, once it is bound.
fn asked_of_volume(args: &Args) -> String {
    let number = |name: &str| args.get(name).map(Value::to_string).unwrap_or_default();
    let (what, name) = if let Some(mute) = args.get("mute") {
        let what = if *mute == true {
            "asked_mute"
        } else {
            "asked_unmute"
        };
        (what, "mute")
    } else if args.contains_key("target") {
        let (current, target) = (number("current"), number("target"));
        let with = [("current", &*current), ("target", &*target)];
        return say("volume", "asked_change", &with);
    } else if args.contains_key("percent") {
        ("asked_set", "percent")
    } else {
        ("asked_is", "")
    };
    say("volume", what, &[(name, &number(name))])
}

/// The same of the media players, with those that it is for.
fn asked_of_media(args: &Args) -> String {
    let players = args.get("players").and_then(Value::as_array);
    let players = players.into_iter().flatten().filter_map(Value::as_str);
    let mut names = names(&players.map(Into::into).collect::<Vec<_>>());
    if names.is_empty() {
        names = say("media", "no_player", &[]);
    }
    let action = args.get("action").and_then(Value::as_str);
    let what = format!("asked_{}", action.unwrap_or_default());
    say("media", &what, &[("names", &names)])
}

impl Group for Sound {
    fn has(&self, tool: &str) -> bool {
        [VOLUME, MEDIA, HEARS].contains(&tool)
    }

    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        let args = asked.args;
        match &*asked.tool.name {
            VOLUME if way(args)? == Some("delta") => {
                let step = json!({"delta": args.get("delta")});
                bound(asked, "check_volume", step, "sound")
            }
            MEDIA if args.get("action") != Some(&"status".into()) => {
                bound(asked, "check_media", json!(args), "players")
            }
            _ => Ok(args.clone()),
        }
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        match &*asked.tool.name {
            VOLUME => volume(asked),
            MEDIA => media(asked),
            _ => Err(hear(asked)),
        }
    }

    fn summary(&self, asked: &Asked<'_>) -> String {
        match &*asked.tool.name {
            VOLUME => asked_of_volume(asked.args),
            MEDIA => asked_of_media(asked.args),
            _ => asked.tool.summary(asked.args).unwrap_or_default(),
        }
    }
}
