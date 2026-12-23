//! `jarvisctl` without a command: what runs, then the live log.

use std::{
    io::{IsTerminal as _, stdout},
    path::Path,
    sync::LazyLock,
    time::SystemTime,
};

use jarvis_services::{Mode, Place, Strata, systemd::Systemd};
use jarvis_settings::folders::Folders;
use serde_json::{Map, Value};

use crate::{
    door::Answer,
    journal,
    line::{LINE, filled},
    logs, private, status,
    strata::Server,
};

const DAY: f64 = 86_400.0;
/// How many days Spotify honours a login.
static LOGIN_DAYS: LazyLock<Option<f64>> = LazyLock::new(|| {
    let spotify = include_str!("../../../contracts/spotify.json");
    let spotify: Value = serde_json::from_str(spotify).ok()?;
    spotify["limits"]["login_days"].as_f64()
});

/// The overview, and on a terminal the live log. `None` for Python.
pub fn answer(state: &Path, python: &Path) -> Option<Answer> {
    let settings = status::settings()?;
    if settings["strata"]["mode"] != "local" {
        return None;
    }
    let place = Place::new(&Folders::of_user()?, false, python)?;
    let systemd = Systemd { place: &place };
    // Python knows what to say when systemd does not answer.
    let unit = |name| Some(systemd.state(name)).filter(|state| state != "unknown");
    let (voice, server) = (unit(journal::JARVIS)?, unit(journal::STRATA)?);
    let model = if server == "active" {
        let strata = Strata::of(&settings, Mode::Normal);
        let state = Server::of(&settings, &strata, &place)?.state()?;
        state.map_or_else(String::new, |state| said("model", &[("state", &state)]))
    } else {
        String::new()
    };
    let shown = |state| LINE.overview.units.get(state).unwrap_or(state);
    let services = [("jarvis", &**shown(&voice)), ("server", &**shown(&server))];
    let mut lines = vec![
        said("services", &services) + &model,
        login(&state.join("spotify-token.json"))?,
        said("help", &[]),
    ];
    if voice != "active" {
        lines.push(said("not_running", &[]));
    } else if stdout().is_terminal() {
        lines.push(said("log", &[]));
        let follow = journal::follow()?;
        return Some(Answer::Goes(Box::new(move || {
            // One that cannot be written ends the log, too.
            let _ = logs::tell(&lines.join("\n"));
            follow()
        })));
    }
    Some(Answer::Said(lines.join("\n") + "\n", 0))
}

/// The sentence `name` of the overview.
pub fn said(name: &str, about: &[(&str, &str)]) -> String {
    filled(&LINE.overview.said[name], about)
}

/// How long the login at Spotify lasts, or how to get one. `None` for a file that is not as Jarvis
/// writes it.
fn login(saved: &Path) -> Option<String> {
    let fix = said("login_fix", &[]);
    let to_mend = |name| {
        Some(said(
            "to_mend",
            &[("login", &said(name, &[])), ("fix", &fix)],
        ))
    };
    let Some(text) = private::text(saved)? else {
        return to_mend("login_missing");
    };
    let saved: Map<String, Value> = serde_json::from_str(&text).ok()?;
    let has = |token: &str| saved.get(token)?.as_str().filter(|token| !token.is_empty());
    has("access_token").and(has("refresh_token"))?;
    saved.get("expires_at")?.as_f64()?;
    let Some(since) = saved.get("authorized_at").and_then(Value::as_f64) else {
        return Some(said("login_undated", &[]));
    };
    let now = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .ok()?;
    let days = ((since + (*LOGIN_DAYS)? * DAY - now.as_secs_f64()) / DAY).floor();
    // A date of Jarvis's own is nowhere near this.
    if days.abs() > 1e6 {
        return None;
    }
    if days <= 0.0 {
        return to_mend("login_expired");
    }
    #[expect(
        clippy::cast_possible_truncation,
        reason = "a whole number below a million"
    )]
    let days = days as i64;
    let soon = if days <= LINE.overview.renew_days {
        said("login_soon", &[("fix", &fix)])
    } else {
        String::new()
    };
    let days = days.to_string();
    Some(said("login", &[("days", &days), ("soon", &soon)]))
}
