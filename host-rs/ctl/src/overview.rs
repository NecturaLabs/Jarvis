//! `jarvisctl` without a command: what runs, then the live log.

use std::{
    collections::BTreeSet,
    io::{IsTerminal as _, stdout},
    path::Path,
    sync::LazyLock,
    time::SystemTime,
};

use jarvis_services::{
    Place,
    systemd::Systemd,
    units::{JARVIS, STRATA},
};
use jarvis_settings::words::strip;
use serde_json::{Map, Value};

use crate::{
    door::Answer,
    journal,
    line::{LINE, filled},
    logs, private,
    server::Server,
    status,
};

const DAY: f64 = 86_400.0;
/// The version of the saved authority over what is heard on the PC.
const GRANT: u64 = 1;
/// How many days Spotify honours a login.
static LOGIN_DAYS: LazyLock<Option<f64>> = LazyLock::new(|| {
    let spotify = include_str!("../../../contracts/spotify.json");
    let spotify: Value = serde_json::from_str(spotify).ok()?;
    spotify["limits"]["login_days"].as_f64()
});

/// The overview, and on a terminal the live log.
pub fn answer(settings: &Map<String, Value>, place: &Place) -> Answer {
    if settings["strata"]["mode"] != "local" {
        let (_, said, code) = status::split(settings, place);
        return Answer::Said(said + "\n", code);
    }
    let systemd = Systemd { place };
    let (voice, server) = (systemd.state(JARVIS), systemd.state(STRATA));
    let state = (server == "active").then(|| Server::usual(settings, place).state());
    let model = state.flatten();
    let model = model.map_or_else(String::new, |state| said("model", &[("state", &state)]));
    let shown = |state| LINE.overview.units.get(state).unwrap_or(state);
    let services = [("jarvis", &**shown(&voice)), ("server", &**shown(&server))];
    let audio = audio(&settings["audio"], Path::new(&place.state));
    let login = Login::of(place);
    let login = match login.is_well {
        true => login.what,
        false => said("to_mend", &[("login", &login.what), ("fix", &login.fix)]),
    };
    let mut lines = vec![
        said("services", &services) + &model,
        said("pc_audio", &[("summary", &audio)]),
        login,
        said("help", &[]),
    ];
    if voice != "active" {
        lines.push(said("not_running", &[]));
    } else if stdout().is_terminal() {
        lines.push(said("log", &[]));
        let follow = journal::follow(settings);
        return Answer::Goes(Box::new(move || {
            // One that cannot be written ends the log, too.
            let _ = logs::tell(&lines.join("\n"));
            follow()
        }));
    }
    Answer::Said(lines.join("\n") + "\n", 0)
}

/// The sentence `name` of the overview.
pub fn said(name: &str, about: &[(&str, &str)]) -> String {
    filled(&LINE.overview.said[name], about)
}

/// Whether the PC's sound is listened to, of which programs, and whether callers have authority.
pub fn audio(settings: &Value, state: &Path) -> String {
    let apps = settings["pc_audio_apps"].as_array().into_iter().flatten();
    let apps: Vec<&str> = apps.filter_map(Value::as_str).collect();
    let granted = granted(&apps, &state.join("pc-audio-authority.json")).unwrap_or(false);
    if settings["listen_to_pc"] != true {
        let name = if granted {
            "audio_off_granted"
        } else {
            "audio_off"
        };
        return said(name, &[]);
    }
    let name = if granted {
        "audio_on_granted"
    } else {
        "audio_on"
    };
    let mut named = apps.join(", ");
    if named.is_empty() {
        named = said("all_audio", &[]);
    }
    said(name, &[("apps", &named)])
}

/// Whether the saved authority is on for these programs. One given for others is off. `None` for a
/// file that is not as Jarvis writes it, which gives none.
fn granted(apps: &[&str], saved: &Path) -> Option<bool> {
    let Some(text) = private::text(saved, private::SHORT)? else {
        return Some(false);
    };
    let saved: Map<String, Value> = serde_json::from_str(&text).ok()?;
    if saved.get("version")?.as_u64()? != GRANT {
        return None;
    }
    let mut now: Vec<_> = apps.iter().map(|app| strip(app).to_lowercase()).collect();
    now.sort_unstable();
    now.dedup();
    Some(saved.get("granted") == Some(&true.into()) && saved.get("apps") == Some(&now.into()))
}

/// The login at Spotify, as it was saved.
pub struct Login {
    /// Whether there is one that Spotify still honours, as far as anyone here can tell.
    pub is_well: bool,
    /// What it is called, with how long it lasts.
    pub what: String,
    /// How to get one.
    pub fix: String,
    /// What it lets Jarvis do.
    pub scopes: BTreeSet<String>,
}

impl Login {
    pub fn of(place: &Place) -> Self {
        let file = Path::new(&place.live_state()).join("spotify-token.json");
        // `None` for a file that is there and is no login: its use says to log in again.
        let saved = private::text(&file, private::SHORT);
        let is_there = !matches!(saved, Some(None));
        let saved = saved.flatten().and_then(|text| tokens(&text));
        let fix = said("login_fix", &[]);
        let since = saved.as_ref().and_then(|saved| saved.get("authorized_at"));
        let days = since.and_then(Value::as_f64).and_then(days_left);
        let (is_well, what) = match days {
            _ if !is_there => (false, said("login_missing", &[])),
            None => (true, said("login_undated", &[])),
            Some(days) if days <= 0 => (false, said("login_expired", &[])),
            Some(days) => {
                let soon = match days <= LINE.overview.renew_days {
                    true => said("login_soon", &[("fix", &fix)]),
                    false => String::new(),
                };
                let days = days.to_string();
                (true, said("login", &[("days", &days), ("soon", &soon)]))
            }
        };
        let scopes = saved.as_ref().and_then(|saved| saved.get("scope"));
        let scopes = scopes.and_then(Value::as_str).unwrap_or_default();
        Self {
            is_well,
            what,
            fix,
            scopes: scopes.split_whitespace().map(str::to_owned).collect(),
        }
    }
}

fn tokens(text: &str) -> Option<Map<String, Value>> {
    let saved: Map<String, Value> = serde_json::from_str(text).ok()?;
    let has = |token: &str| saved.get(token)?.as_str().filter(|token| !token.is_empty());
    has("access_token").and(has("refresh_token"))?;
    saved.get("expires_at")?.as_f64()?;
    Some(saved)
}

fn days_left(since: f64) -> Option<i64> {
    let now = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .ok()?;
    let days = ((since + (*LOGIN_DAYS)? * DAY - now.as_secs_f64()) / DAY).floor();
    #[expect(
        clippy::cast_possible_truncation,
        reason = "a date of Jarvis's own is nowhere near the end of the numbers"
    )]
    Some(days as i64)
}
