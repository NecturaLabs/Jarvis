//! The settings that a request's tools run under: the profile's own, within what the server allows
//! The user's commands can write the profile, so what the server says holds.

use std::path::Path;

use jarvis_contracts::CHOICES;
use jarvis_operations::{There, pc::boundary};
use jarvis_services::{Place, builds::find};
use jarvis_settings::definition::DEFINITION;
use jarvis_tools_guides::shelf::Shelf;
use jarvis_tools_pc::boundary::Boundary;
use jarvis_tools_spotify::tokens::has_login;
use serde::Deserialize;
use serde_json::{Map, Value, json};

use crate::engine::turn::start::{OF_A_LONG_RUN, is_budget, shipped};

type Object = Map<String, Value>;

const EFFORTS: [&str; 4] = CHOICES.at("effort").names();
const FORMATS: [&str; 3] = ["concise", "normal", "verbose"];
const USUAL_EFFORT: &str = "high";
const VIDEOS: &str = "watch_video";
/// How long one command may run, unless the server says so.
const SHELL_S: u64 = 300;
const LONGEST_SHELL_S: u64 = 3600;
/// What reads a PDF. Without one of them none is made black.
pub const READ_PDF: [&str; 6] = [
    "bwrap",
    "prlimit",
    "pdftotext",
    "pdftoppm",
    "pdfimages",
    "pdffonts",
];
/// The budgets that a server may set.
const SET: [&str; 14] = [
    "max_seconds",
    "max_steps",
    "max_tool_calls",
    "max_lookups",
    "thorough_seconds",
    "thorough_lookups",
    "no_progress_calls",
    "reply_tokens",
    "tool_text_chars",
    "memory_tokens",
    "auto_compact_percent",
    "thinking_tokens",
    "thinking_raised_tokens",
    "response_format",
];

/// What the server says of a request before its first call.
#[derive(Default, Deserialize)]
#[serde(default)]
pub struct First {
    /// The name of this server's application at Spotify, if the user may use it.
    pub spotify: String,
    pub search_url: String,
    /// The model can be shown pictures.
    pub vision: bool,
    pub videos: bool,
    pub limits: Limits,
    pub window: Value,
    pub effort: String,
    /// The account is of whom this Jarvis belongs to.
    pub web_owner: bool,
    /// The version of Jarvis.
    pub version: String,
    /// Whether the server wants to know what the profile's Jarvis is told.
    pub describe: bool,
    pub log_level: String,
    /// The user's words, with those they added before a restart.
    pub words: String,
    /// What the request is called.
    pub run_id: String,
    /// The chat, which a search of earlier ones leaves out.
    pub session: String,
    /// The links that the chat has.
    pub web_state: String,
    /// The second at which the request began.
    pub began: Option<i64>,
    /// The sites of the account, the one of the chat, and whether it changed something after that.
    pub sites: Vec<Value>,
    pub chat_site: String,
    /// The whole address of the chat's site, online or not.
    pub site_link: String,
    pub chat_went_on: Option<bool>,
}

/// The budgets of the server's settings, `[chat]` and `[coding.chat]`.
#[derive(Default, Deserialize)]
#[serde(default)]
pub struct Limits {
    chat: Object,
    coding: Object,
    shell_s: Value,
}

/// How long one command may run, in seconds.
fn shell_s(said: &Value) -> u64 {
    let said = said.as_u64();
    let said = said.filter(|seconds| (1..=LONGEST_SHELL_S).contains(seconds));
    said.unwrap_or(SHELL_S)
}

/// Puts the budgets that the server sent into `section`, but for those that are none.
fn limit(section: &mut Value, name: &str, given: &Object) {
    for budget in SET {
        let known = DEFINITION.settings.at(&format!("{name}.{budget}"));
        let Some(value) = given.get(budget).filter(|_| known.is_some()) else {
            continue;
        };
        let is_one = match budget {
            "response_format" => FORMATS.iter().any(|known| value == known),
            _ => is_budget(budget, value),
        };
        if is_one {
            section[budget] = value.clone();
        }
    }
}

/// Uses the budgets of one long run where the chat's are as they ship.
fn long_run(chat: &mut Value, coding: &Value) {
    for name in OF_A_LONG_RUN {
        let is_usual = chat[name].as_f64() == shipped(&format!("chat.{name}")).as_f64();
        if is_usual && let Some(long) = coding.get(name).filter(|it| !it.is_null()) {
            chat[name] = long.clone();
        }
    }
}

/// Starts each request at `effort`. A ceiling below it is raised to it, and a higher one stays, so the
/// model may still think harder.
fn think(chat: &mut Value, effort: &str) {
    let place = |effort: &str| EFFORTS.iter().position(|known| *known == effort);
    let Some(level) = place(effort) else {
        return;
    };
    let most = place(chat["thinking_max"].as_str().unwrap_or_default());
    if most.is_none_or(|most| most < level) {
        chat["thinking_max"] = effort.into();
    }
    chat["thinking"] = effort.into();
}

/// The profile's settings as this request has them. `plugins` is that section as it ships, and
/// `root` the user's folder.
pub fn under(
    first: &First,
    mut values: Object,
    plugins: Value,
    place: &Place,
    root: &str,
) -> Object {
    let limits = &first.limits;
    limit(&mut values["chat"], "chat", &limits.chat);
    let coding = &mut values["coding"];
    limit(&mut coding["chat"], "coding.chat", &limits.coding);
    coding["chat"]["auto"] = false.into();
    coding["shell"]["enabled"] = false.into();
    coding["write_roots"] = json!([]);
    let long = coding["chat"].clone();
    let chat = &mut values["chat"];
    long_run(chat, &long);
    let effort = Some(&*first.effort).filter(|effort| !effort.is_empty());
    think(chat, effort.unwrap_or(USUAL_EFFORT));
    chat["tools"] = "all".into();
    chat["browser"] = true.into();
    if !first.search_url.is_empty() {
        values["research"]["searxng_url"] = (*first.search_url).into();
    }
    if !first.videos {
        values["boundaries"]["classes"][VIDEOS] = "deny".into();
    }
    values["channels"]["shared"] = false.into();
    values["plugins"] = plugins;
    values["privacy"]["transcripts"] = true.into();
    let login = Path::new(&place.live_state()).join("spotify-token.json");
    let music = has_login(&login).then_some(&*first.spotify);
    values["spotify"]["client_id"] = music.unwrap_or_default().into();
    let strata = &mut values["strata"];
    if let Some(window) = served(&first.window) {
        strata["context"] = window.into();
    }
    strata["mode"] = "remote".into();
    strata["remote_pictures"] = first.vision.into();
    // Nothing of the PC is there but the user's folder. What the profile shuts stays shut.
    let files = &mut values["files"];
    files["workspace"] = root.into();
    files["read_roots"] = json!([root]);
    files["write_roots"] = json!([root]);
    files["hidden_allow"] = json!([]);
    values
}

/// A window that a model server can have.
fn served(window: &Value) -> Option<u64> {
    let limits = &DEFINITION.settings.at("strata.context")?.limits;
    let (least, most) = (limits.min?, limits.max?);
    let window = window.as_u64()?;
    #[expect(clippy::cast_precision_loss, reason = "a window is far below 2^52")]
    (least..=most).contains(&(window as f64)).then_some(window)
}

/// Where the tools may read and write.
pub fn files(values: &Object, place: &Place) -> Option<Boundary> {
    Some(Boundary {
        opens_every_name: true,
        ..boundary(values, place, true)?
    })
}

/// What is there for the tools of a request.
pub fn there(first: &First, values: &Object, place: &Place) -> Option<There> {
    let boundary = files(values, place)?;
    let own = |folder: &Path| boundary.show(folder);
    let is_there = |program: &str| find(program, place).is_some();
    Some(There {
        browser: is_there("agent-browser"),
        bwrap: false,
        pdf: READ_PDF.into_iter().all(is_there),
        workspace: boundary.workspace.as_deref().map(own),
        only_workspace: boundary.is_only_workspace(),
        opens_every_name: true,
        guides: Shelf::of_web(),
        web_shell_s: shell_s(&first.limits.shell_s),
        ..There::default()
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn shipped_values() -> Object {
        let folders = jarvis_settings::folders::Folders {
            home: "/h".into(),
            config: "/h/c".into(),
            state: "/h/s".into(),
            data: "/h/d".into(),
        };
        let shipped = jarvis_settings::parse("", &folders);
        shipped
            .unwrap_or_else(|refused| panic!("{}", refused.said))
            .values
    }

    fn limited(name: &str, given: Value) -> Value {
        let values = shipped_values();
        let mut section = match name {
            "chat" => values["chat"].clone(),
            _ => values["coding"]["chat"].clone(),
        };
        limit(&mut section, name, given.as_object().expect("a table"));
        section
    }

    #[test]
    fn the_servers_budgets_take_the_place_of_the_profiles() {
        let given =
            json!({"max_tool_calls": 7, "auto_compact_percent": 100, "response_format": "verbose"});
        for name in ["chat", "coding.chat"] {
            let section = limited(name, given.clone());
            for (budget, value) in given.as_object().expect("a table") {
                let is_known = DEFINITION
                    .settings
                    .at(&format!("{name}.{budget}"))
                    .is_some();
                let expected = if is_known { value } else { &Value::Null };
                assert_eq!(&section[budget], expected, "{name}.{budget}");
            }
        }
        assert!(limited("chat", json!({"max_seconds": null}))["max_seconds"].is_null());
    }

    #[test]
    fn a_budget_that_is_none_is_left_out() {
        let usual = limited("chat", json!({}));
        for wrong in [
            json!({"max_seconds": "9999"}),
            json!({"max_seconds": true}),
            json!({"max_tool_calls": -1}),
            json!({"max_tool_calls": 1e300}),
            json!({"auto_compact_percent": 0}),
            json!({"auto_compact_percent": 101}),
            json!({"response_format": "loud"}),
            json!({"response_format": 1}),
            json!({"tools": "none", "browser": false}),
        ] {
            assert_eq!(limited("chat", wrong.clone()), usual, "{wrong}");
        }
        let line = r#"{"limits": {"chat": {"max_seconds": NaN}}}"#;
        assert!(serde_json::from_str::<First>(line).is_err());
    }

    #[test]
    fn an_effort_raises_the_ceiling_and_never_lowers_it() {
        for (effort, had, thinking, most) in [
            ("none", "high", "none", "high"),
            ("low", "high", "low", "high"),
            ("high", "high", "high", "high"),
            ("high", "low", "high", "high"),
            ("medium", "none", "medium", "medium"),
            ("extreme", "low", "before", "low"),
        ] {
            let mut chat = json!({"thinking": "before", "thinking_max": had});
            think(&mut chat, effort);
            let expected = json!({"thinking": thinking, "thinking_max": most});
            assert_eq!(chat, expected, "{effort} over {had}");
        }
    }

    #[test]
    fn a_command_runs_as_long_as_the_server_says_within_an_hour() {
        for (said, seconds) in [
            (json!(1), 1),
            (json!(3600), 3600),
            (json!(0), SHELL_S),
            (json!(3601), SHELL_S),
            (json!("60"), SHELL_S),
            (json!(true), SHELL_S),
            (Value::Null, SHELL_S),
        ] {
            assert_eq!(shell_s(&said), seconds, "{said}");
        }
    }
}
