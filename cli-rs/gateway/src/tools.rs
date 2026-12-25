use std::sync::atomic::{AtomicBool, Ordering};

use serde_json::{Value, json};

use crate::{
    Gateway, SearchLimits, callers,
    http::{Failure, Result},
    outlook,
};

pub(crate) fn invalid_args() -> Failure {
    Failure::new("invalid_arguments", "Invalid arguments for this operation.")
}

pub(crate) fn required<'a>(args: &'a Value, name: &str) -> Result<&'a str> {
    args[name]
        .as_str()
        .filter(|s| !s.is_empty())
        .ok_or_else(invalid_args)
}

pub(crate) fn answer(ok: bool, text: impl Into<String>, origin: &str) -> Value {
    json!({"ok":ok,"text":text.into(),"origin":origin,"reason":if ok {""} else {"failed"},"dispatched":true})
}

pub(crate) fn disabled() -> Failure {
    Failure::new("tool_disabled", "This tool is disabled.")
}

pub(crate) fn failure(
    error: Failure,
    name: &str,
    origin: &str,
    action: bool,
    for_callers: bool,
) -> Value {
    let uncertain = action && error.dispatched && (error.status == 0 || error.status >= 500);
    let reason = match (uncertain, error.status, error.code.as_str()) {
        (true, _, _) => "uncertain",
        (_, 409, _) => "stale",
        (_, 429, _) => "usage_limit",
        (_, _, "stale" | "review_read") => "stale",
        (
            _,
            _,
            "invalid_arguments" | "tool_disabled" | "cancelled" | "timeout" | "invalid_token"
            | "network" | "unsupported",
        ) => &error.code,
        _ => "blocked",
    };
    let text = match reason {
        "uncertain" => {
            "The server could not confirm the change. Check its outcome before retrying."
        }
        "stale" if error.status == 409 => {
            if name.starts_with("site_") || name == "workspace_rename" {
                &error.message
            } else {
                "Remote conflict. Read the file again and reconcile changes."
            }
        }
        _ if for_callers => callers::failure(&error),
        _ => &error.message,
    };
    json!({"ok":false,"text":text,"origin":origin,"reason":reason,"category":reason,
        "dispatched":error.dispatched,"uncertain":uncertain,"acted":false})
}

impl Gateway {
    /// Execute one already authorized, schema-validated remote operation.
    /// Outside content is returned verbatim with its origin for the agent to delimit.
    /// `gives` holds the parts of a look-up or a list of sites whose addresses may be opened as
    /// they are, without the words the model asked with.
    pub fn execute(&mut self, name: &str, args: &Value, cancel: &AtomicBool) -> Value {
        self.execute_inner(name, args, cancel, &mut SearchLimits::default())
    }

    /// Restrict optional searches after a failed page read. Disabled tools stay disabled.
    pub fn read_with_search_limits(
        &mut self,
        args: &Value,
        cancel: &AtomicBool,
        searches: &mut SearchLimits,
    ) -> Value {
        self.execute_inner("web_read", args, cancel, searches)
    }

    fn execute_inner(
        &mut self,
        name: &str,
        args: &Value,
        cancel: &AtomicBool,
        searches: &mut SearchLimits,
    ) -> Value {
        let origin = if name.starts_with("spotify_") {
            "spotify"
        } else if name.starts_with("web_") || name.starts_with("reddit_") {
            "web"
        } else if matches!(name, "time_now" | "weather") {
            "tool"
        } else {
            "file"
        };
        let action = match origin {
            "spotify" => !matches!(name, "spotify_playlists" | "spotify_now_playing"),
            "file" => matches!(
                name,
                "workspace_write"
                    | "workspace_delete"
                    | "workspace_rename"
                    | "artifact_create"
                    | "artifact_update"
                    | "artifact_delete"
                    | "site_change"
            ),
            _ => false,
        };
        let result = if cancel.load(Ordering::Acquire) {
            Err(Failure::new("cancelled", "Request cancelled."))
        } else if self.disabled.contains(name) || self.for_callers && !callers::may(name, args) {
            Err(disabled())
        } else if !args.is_object() {
            Err(invalid_args())
        } else {
            match name {
                "time_now" => outlook::time_now(args, jiff::Timestamp::now()).map(outlook::answer),
                "weather" => outlook::weather(args, jiff::Timestamp::now(), &mut |url, query| {
                    outlook::fetch(url, query, cancel)
                })
                .map(outlook::answer),
                "web_search" | "web_read" | "reddit_search" | "reddit_read" => {
                    self.lookup(name, args, cancel, searches)
                }
                "workspace_list" | "workspace_read" | "workspace_write" | "workspace_delete"
                | "workspace_rename" | "artifact_create" | "artifact_update" | "artifact_list"
                | "artifact_delete" => self.workspace(name, args, cancel),
                "site_list" | "site_change" => self.sites(name, args, cancel),
                "spotify_play"
                | "spotify_pause"
                | "spotify_resume"
                | "spotify_seek"
                | "spotify_next"
                | "spotify_previous"
                | "spotify_set_volume"
                | "spotify_change_volume"
                | "spotify_shuffle"
                | "spotify_repeat"
                | "spotify_queue"
                | "spotify_like"
                | "spotify_playlists"
                | "spotify_now_playing" => self.spotify(name, args, cancel),
                _ => Err(Failure::new("unsupported", "Unknown remote operation.")),
            }
        };
        match result {
            Ok(mut value) => {
                value["acted"] = json!(action && value["ok"] == true);
                value
            }
            Err(error) => failure(error, name, origin, action, self.for_callers),
        }
    }

    fn spotify(&self, name: &str, args: &Value, cancel: &AtomicBool) -> Result<Value> {
        let result = self.session.json(
            "POST",
            "/gateway/v1/spotify/action",
            &if self.for_callers {
                json!({"op":name,"args":args,"callers":true})
            } else {
                json!({"op":name,"args":args})
            },
            cancel,
        )?;
        let text = result["text"].as_str().ok_or_else(Failure::invalid)?;
        let ok = result["ok"].as_bool().ok_or_else(Failure::invalid)?;
        // Keep the host's status category in receipts. Descriptions from the
        // service are still enclosed as Spotify data by the client tool loop.
        let source = if result["origin"] == "tool_status" {
            "tool_status"
        } else {
            "spotify"
        };
        Ok(answer(ok, text, source))
    }
}
