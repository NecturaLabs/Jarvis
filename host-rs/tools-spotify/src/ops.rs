//! What a request does on Spotify: the settings it is held to, what it answers, and the commands
//! every operation is made of.

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
};

use http::Method;
use jarvis_tools_web::text::{is_printable, is_space};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::{
    Caller,
    api::{Api, Device, Request, pick_device},
    facts::say,
    failed::{Done, Failed, Kind},
    heard::Heard,
    names::{self, Item},
};

/// The owner's settings, and what this caller may do. Whoever calls has checked that a change to a
/// playlist is the owner's own wish, and says so with `playlist_changes`.
#[derive(Clone, Deserialize)]
pub struct Setting {
    pub device_name: String,
    pub close_match: f64,
    pub loose_match: f64,
    pub queue_max: usize,
    pub search_pages: usize,
    pub library_refresh_s: f64,
    #[serde(default)]
    pub playlist_changes: bool,
}

/// A finished operation, as Python's `Result`.
#[derive(Debug, Serialize)]
pub struct Answer {
    pub ok: bool,
    pub text: String,
    /// Whether the text holds Spotify's words.
    pub outside: bool,
    /// The whole answer for the owner, or "" when the model words it.
    pub spoken: String,
    pub note: String,
    /// It is not `ok`, and yet something was done.
    pub acted: bool,
}

impl Answer {
    pub fn new(text: impl Into<String>) -> Self {
        Self {
            ok: true,
            text: text.into(),
            outside: false,
            spoken: String::new(),
            note: String::new(),
            acted: false,
        }
    }

    /// A text that holds names from Spotify.
    pub fn spotify(text: impl Into<String>) -> Self {
        Self {
            outside: true,
            ..Self::new(text)
        }
    }

    pub fn failed(text: impl Into<String>) -> Self {
        Self {
            ok: false,
            ..Self::new(text)
        }
    }

    pub fn spoken(self, spoken: impl Into<String>) -> Self {
        Self {
            spoken: spoken.into(),
            ..self
        }
    }

    pub fn note(self, note: impl Into<String>) -> Self {
        Self {
            note: note.into(),
            ..self
        }
    }

    pub fn acted(self) -> Self {
        Self {
            acted: true,
            ..self
        }
    }
}

/// How a failed result begins (`jarvis/wording.py`).
#[derive(Clone, Copy)]
pub enum Prefix {
    Failed,
    Stopped,
    Uncertain,
}

/// `prefix: reason. step`, with one full stop after each.
pub fn line(prefix: Prefix, reason: &str, step: &str) -> String {
    let prefix = match prefix {
        Prefix::Failed => "Failed",
        Prefix::Stopped => "Stopped",
        Prefix::Uncertain => "Uncertain",
    };
    let mut words = format!("{prefix}: {}", sentence(reason));
    if !step.is_empty() {
        words.push(' ');
        words.push_str(&sentence(step));
    }
    words
}

fn sentence(text: &str) -> String {
    let mut text = text.trim_matches(is_space);
    while text.ends_with("..") {
        text = &text[..text.len() - 1];
    }
    if text.is_empty() || text.ends_with(['.', '?', '!']) {
        text.to_owned()
    } else {
        format!("{text}.")
    }
}

pub fn on(on: bool) -> &'static str {
    if on { "on" } else { "off" }
}

pub fn plural(count: usize) -> &'static str {
    if count == 1 { "" } else { "s" }
}

/// `str(value or "")` of an argument.
pub fn asked<'a>(args: &'a Item, key: &str) -> &'a str {
    names::text(args, key)
}

pub fn whole(args: &Item, key: &str, otherwise: i64) -> i64 {
    args.get(key).and_then(Value::as_i64).unwrap_or(otherwise)
}

pub fn count_of(args: &Item) -> usize {
    usize::try_from(whole(args, "count", 1)).unwrap_or(0)
}

/// When a song was sent to the queue, and how long it is.
#[derive(Clone, Copy)]
pub struct Sent {
    pub at: f64,
    pub length: f64,
}

/// What an account's requests share.
#[derive(Default)]
pub struct Remembered {
    pub heard: Heard,
    pub playlists: tokio::sync::Mutex<Option<(f64, Arc<Vec<Item>>)>>,
    recent: Mutex<HashMap<String, Sent>>,
}

impl Remembered {
    /// What was queued lately, by what makes a song the same.
    pub fn recent(&self) -> MutexGuard<'_, HashMap<String, Sent>> {
        self.recent.lock().unwrap_or_else(PoisonError::into_inner)
    }
}

/// One request at work.
#[derive(Clone, Copy)]
pub struct Call<'a> {
    pub api: &'a Api,
    pub setting: &'a Setting,
    pub caller: &'a dyn Caller,
    pub kept: &'a Remembered,
}

impl Call<'_> {
    pub async fn now(&self) -> f64 {
        self.api.world.now().await
    }

    /// The player to use, or `None` when none will do. A device named in the settings that is not
    /// listed is not quietly replaced by another, unless that is the only one there is.
    async fn listed_device(&self) -> Done<Option<Device>> {
        let devices = self.api.devices().await?;
        let preferred = &self.setting.device_name;
        let found = pick_device(&devices, preferred).cloned();
        Ok(found.filter(|found| {
            preferred.is_empty()
                || devices.len() <= 1
                || names::folded(&found.name) == names::folded(preferred)
        }))
    }

    /// A player that takes commands, and whether playback was started on it. Spotify is never
    /// opened here: the owner is asked first.
    pub async fn bring_up(&self, play: bool) -> Done<(Device, bool)> {
        let Some(device) = self.listed_device().await? else {
            let closed = say("device", "closed", &[]);
            let preferred = &self.setting.device_name;
            let words = if !preferred.is_empty() && !self.api.devices().await?.is_empty() {
                let fill = [("name", &*quoted(preferred)), ("closed", &closed)];
                say("device", "not_listed", &fill)
            } else {
                closed
            };
            return Err(Failed::new(Kind::NoDevice, words));
        };
        if device.is_active {
            return Ok((device, false));
        }
        self.api.transfer(&device.id, play).await?;
        Ok((device, play))
    }

    /// Sends a command, and once more to a player brought up for it when none was active.
    pub async fn player_call(&self, method: Method, request: Request<'_>) -> Done<()> {
        match self.api.request(method.clone(), request.clone()).await {
            Err(failed) if failed.kind == Kind::NoDevice => {
                let (device, _) = self.bring_up(false).await?;
                let request = request.with("device_id", device.id);
                self.api.request(method, request).await.map(drop)
            }
            sent => sent.map(drop),
        }
    }

    /// Starts playback, on the device named in the settings when there is one.
    pub async fn start(&self, body: &Value) -> Done<()> {
        let request = Request::to("/me/player/play").body(body.clone());
        if self.setting.device_name.is_empty() {
            return self.player_call(Method::PUT, request).await;
        }
        let (device, _) = self.bring_up(false).await?;
        let request = request.with("device_id", device.id);
        self.api.request(Method::PUT, request).await.map(drop)
    }
}

/// `repr(text)` of a name from the settings.
fn quoted(text: &str) -> String {
    let double = text.contains('\'') && !text.contains('"');
    let mut shown = String::new();
    for c in text.chars() {
        match (c, u32::from(c)) {
            ('\'', _) if !double => shown.push_str("\\'"),
            ('\\', _) => shown.push_str("\\\\"),
            ('\n', _) => shown.push_str("\\n"),
            ('\r', _) => shown.push_str("\\r"),
            ('\t', _) => shown.push_str("\\t"),
            (c, _) if is_printable(c) => shown.push(c),
            (_, code @ ..=0xff) => shown += &format!("\\x{code:02x}"),
            (_, code @ ..=0xffff) => shown += &format!("\\u{code:04x}"),
            (_, code) => shown += &format!("\\U{code:08x}"),
        }
    }
    let mark = if double { '"' } else { '\'' };
    format!("{mark}{shown}{mark}")
}

/// `text` as an argument of the call that runs, beside what was asked.
pub fn bound<const N: usize>(args: &Item, more: [(&str, Value); N]) -> Item {
    let mut args = args.clone();
    args.extend(more.map(|(key, value)| (key.to_owned(), value)));
    args
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_line_has_one_full_stop_after_each_part() {
        let words = line(Prefix::Failed, "nothing is playing", "Tell the owner.");
        assert_eq!(words, "Failed: nothing is playing. Tell the owner.");
        assert_eq!(
            line(Prefix::Stopped, " it ended...", ""),
            "Stopped: it ended."
        );
        assert_eq!(line(Prefix::Uncertain, "why?", ""), "Uncertain: why?");
    }

    #[test]
    fn a_name_is_quoted_as_python_quotes_it() {
        assert_eq!(quoted("Desk"), "'Desk'");
        assert_eq!(quoted("Sam's desk"), "\"Sam's desk\"");
        assert_eq!(quoted("Sam's \"desk\""), "'Sam\\'s \"desk\"'");
    }
}
