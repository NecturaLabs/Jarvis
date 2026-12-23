//! What fills the open places of a definition, from the settings and what is there.

use jarvis_program::python::{general, text_of};
use jarvis_settings::{voices, words::strip};
use jarvis_tools_guides::shelf::{most_file_parts, most_parts};
use serde_json::{Map, Value, json};

use crate::{
    contract::{INDEX, elsewhere, number},
    offer::{Ask, Limits},
    reading::Given,
};

/// What the definition `name` must be given. `has` says whether a tool is offered.
pub fn given(name: &str, ask: &Ask<'_>, limits: &Limits, has: &impl Fn(&str) -> bool) -> Given {
    let there = ask.there;
    let given = match name {
        "about_jarvis" | "browser_act" | "browser_open" => json!({"web": ask.is_web()}),
        "artifact_create" => {
            let categories = names("choices.artifact_category").filter(|name| *name != "html");
            json!({"categories": categories.collect::<Vec<_>>()})
        }
        "artifact_update" | "artifact_list" | "artifact_delete" => {
            let categories: Vec<_> = names("choices.artifact_category").collect();
            let after_first = number("limits.artifact.name_characters") - 1;
            let categories = categories.join("|");
            let name = format!("[a-zA-Z0-9][a-zA-Z0-9._-]{{0,{after_first}}}");
            json!({"path": format!("artifacts/(?:{categories})/{name}")})
        }
        "list_dir" | "search_files" => files(ask),
        "memory_search" => {
            let pages = number("memory.search_depth") / number("memory.ranking.search_hits");
            json!({"pages": pages})
        }
        "no_action" => {
            let most = number("limits.reply.most_characters_per_token");
            json!({"aloud": ask.by_voice(), "characters": limits.reply_tokens * most})
        }
        "open_app" => {
            let programs = ask.setting("apps", "programs").as_object();
            let mut programs: Vec<_> = programs.into_iter().flat_map(Map::keys).collect();
            programs.sort_unstable();
            let programs: Vec<_> = programs.into_iter().map(String::as_str).collect();
            json!({
                "programs": programs.join(", "),
                "installed": ask.setting("apps", "installed"),
                "workspaces": workspaces(),
            })
        }
        "os_skill" => json!({
            "files": there.guides.files(ask.by_voice(), ask.coding),
            "parts": most_file_parts(limits.tool_text_chars),
        }),
        "pc_audio_listen" => json!({"heard": heard(ask), "recall": there.voice.recalls_s}),
        "pc_screenshot" | "pc_watch" | "pc_window" | "pc_windows" => {
            json!({"workspaces": workspaces()})
        }
        "pc_stats" => json!({"disk_health": there.disk_health}),
        "read_file" => {
            let mut given = files(ask);
            given["every_name"] = there.opens_every_name.into();
            given
        }
        "read_jarvis_file" => json!({"files": there.own_files}),
        "read_skill" => {
            let mut guides = there.guides.readable(has);
            if ask.is_web() {
                guides.retain(|guide| !INDEX.web.without_guides.contains(&guide.name));
            }
            let names: Vec<_> = guides.iter().map(|guide| guide.name.as_str()).collect();
            json!({"names": names, "parts": most_parts(&guides, limits.tool_text_chars)})
        }
        "reddit_read" | "web_read" => json!({"spoken": ask.by_voice()}),
        "reddit_search" => json!({"spoken": ask.by_voice(), "deepens": true}),
        "run_command" => {
            let shell = &ask.settings["coding"]["shell"];
            json!({
                "seconds": general(shell["timeout_s"].as_f64().unwrap_or_default(), 6),
                "keeps": shell["max_background"].as_u64() > Some(0),
            })
        }
        "run_command@web" => json!({"seconds": there.web_shell_s}),
        "set_owner_details" => {
            json!({"person": if ask.is_web() { "user" } else { "owner" }})
        }
        "set_persona" => json!({"spoken": !ask.is_web(), "codes": languages()}),
        "set_voice" => {
            let voices = voices::all(&ask.settings["audio"]);
            let line = |voice: &voices::Voice| {
                format!("{} ({}): {}", voice.choice(), voice.name(), voice.summary())
            };
            json!({
                "listed": voices.iter().map(line).collect::<Vec<_>>().join("\n"),
                "voices": voices.iter().map(voices::Voice::choice).collect::<Vec<_>>(),
            })
        }
        "spotify_library" | "spotify_queue" => {
            let setting = ask.settings["spotify"].as_object();
            return setting.map_or_else(Given::new, |setting| of_spotify(name, setting));
        }
        "switch_model" => switch(ask),
        "think_harder" => json!({"efforts": limits.raised}),
        "web_search" => json!({
            "spoken": ask.by_voice(),
            "deepens": true,
            "check_sources": ask.is_web(),
        }),
        "write_file" => {
            let mut given = files(ask);
            given["part"] = part(limits.reply_tokens).into();
            given
        }
        _ => json!({}),
    };
    match given {
        Value::Object(given) => given,
        _ => Given::new(),
    }
}

/// The same for a tool of Spotify, from `[spotify]`.
pub fn of_spotify(name: &str, setting: &Map<String, Value>) -> Given {
    let given = match name {
        "spotify_library" => Some(("playlists", "playlist_changes")),
        "spotify_queue" => Some(("most", "queue_max")),
        _ => None,
    };
    let given = given.map(|(place, name)| (place.to_owned(), setting[name].clone()));
    given.into_iter().collect()
}

/// The names of an object in another contract.
fn names(path: &str) -> impl Iterator<Item = &'static str> {
    let object = elsewhere(path).and_then(Value::as_object);
    object.into_iter().flat_map(Map::keys).map(String::as_str)
}

fn files(ask: &Ask<'_>) -> Value {
    let label = ask.there.workspace.as_deref().unwrap_or("/workspace");
    json!({"in_workspace": ask.there.only_workspace, "label": label})
}

/// How much text one call may carry: half an answer, which leaves room for the call.
fn part(reply_tokens: usize) -> usize {
    let answer = reply_tokens * number("limits.reply.characters_per_token") / 100 * 100;
    (answer / 2).clamp(1, number("limits.reply.write_file_characters"))
}

fn workspaces() -> Vec<String> {
    (1..=number("desktop.workspaces"))
        .map(|at| at.to_string())
        .collect()
}

fn languages() -> String {
    let spoken = elsewhere("languages.spoken").and_then(Value::as_object);
    let spoken = spoken.into_iter().flatten();
    let spoken = spoken.map(|(code, language)| format!("{code} {}", text_of(&language["name"])));
    spoken.collect::<Vec<_>>().join(", ")
}

/// Whose audio PC audio is, as the settings have it.
fn heard(ask: &Ask<'_>) -> String {
    let apps = ask
        .setting("audio", "pc_audio_apps")
        .as_array()
        .into_iter()
        .flatten();
    let apps = apps.filter_map(|app| Some(strip(app.as_str()?)));
    let apps: Vec<_> = apps.filter(|app| !app.is_empty()).collect();
    let (sentence, apps) = match apps.split_last() {
        None => ("heard_all", String::new()),
        Some((only, [])) => ("heard_one", (*only).to_owned()),
        Some((last, before)) => ("heard_some", format!("{} and {last}", before.join(", "))),
    };
    let sentence = elsewhere(&format!("texts.pc_audio.{sentence}")).map(text_of);
    let sentence = sentence.unwrap_or_default();
    jarvis_program::words::fill(&sentence, &[("apps", &apps)])
}

fn switch(ask: &Ask<'_>) -> Value {
    let (coding, loads) = (ask.coding, ask.there.switch_loads);
    let is_remote = ask.setting("strata", "mode") == "remote";
    let title = Some(ask.there.coding_title.as_str()).filter(|title| !title.is_empty());
    let title = title.filter(|_| !coding && loads);
    json!({
        "to": if coding { "normal" } else { "coding" },
        "starts": !coding,
        "ends": coding && loads,
        "moves_off": coding && !loads,
        "usual": if is_remote { "usual settings" } else { "usual model" },
        "title": title.map(|title| format!("{title}, ")).unwrap_or_default(),
        "chat": !loads,
        "remote": loads && is_remote,
    })
}
