//! Media belongs to one local chat. The caller enforces project trust, mode and tool schemas.
mod attachments;
mod files;
mod process;
#[cfg(all(test, unix))]
#[path = "../../tests/program/mod.rs"]
mod program;
mod site;

#[cfg(target_os = "linux")]
mod preview;
#[cfg(target_os = "linux")]
mod worker;

pub use attachments::{Original, Submission, prepare, submission};
#[cfg(target_os = "linux")]
#[doc(hidden)]
pub use worker::run as run_preview_worker;

use serde_json::{Value, json};
use std::{
    path::PathBuf,
    sync::atomic::{AtomicBool, Ordering},
};

type Result<T> = std::result::Result<T, &'static str>;
const CANCELLED: &str = "Cancelled.";
const UNAVAILABLE: &str = "Isolated browser unavailable. Rendered checks are blocked.";

fn check(cancel: &AtomicBool) -> Result<()> {
    if cancel.load(Ordering::Acquire) {
        Err(CANCELLED)
    } else {
        Ok(())
    }
}

pub struct Media {
    root: PathBuf,
    site: Option<site::Site>,
    #[cfg(target_os = "linux")]
    previews: preview::Previews,
}

impl Media {
    pub fn new(root: PathBuf) -> Self {
        Self {
            root,
            site: None,
            #[cfg(target_os = "linux")]
            previews: preview::Previews::default(),
        }
    }

    pub fn available(&self, name: &str) -> bool {
        match name {
            "serve_site" => process::installed("bun", &self.root).is_some(),
            #[cfg(target_os = "linux")]
            "preview_open" | "preview_inspect" | "preview_interact" | "preview_close" => {
                preview::Runtime::find(&self.root).is_some()
            }
            _ => false,
        }
    }

    pub fn execute(
        &mut self,
        name: &str,
        args: &Value,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Value {
        let result = check(cancel).and_then(|()| match name {
            "serve_site" => site::serve(&self.root, &mut self.site, args, cancel, approve),
            #[cfg(target_os = "linux")]
            "preview_open" | "preview_inspect" | "preview_interact" | "preview_close" => {
                self.previews.execute(&self.root, name, args, cancel)
            }
            _ => Err(UNAVAILABLE),
        });
        result.unwrap_or_else(|text| {
            let reason = match text {
                CANCELLED => "cancelled",
                site::DECLINED => "denied",
                _ => "blocked",
            };
            let found = args["path"]
                .as_str()
                .and_then(|path| files::in_the_way(&self.root, path, name == "serve_site", text));
            let text = match found {
                Some(file) => format!("{text} In the way: {file}"),
                None => text.to_owned(),
            };
            // Written here, not by the page: naming a file must not make it untrusted.
            json!({"ok":false, "text":text, "reason":reason, "own_words":true})
        })
    }

    /// Only the local check runner can attest a freshly built output. Never accept this from tool arguments.
    pub fn bind_build(&mut self, path: &str) -> bool {
        #[cfg(target_os = "linux")]
        {
            self.previews.bind(&self.root, path).is_ok()
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = path;
            false
        }
    }

    pub fn clear(&mut self) {
        self.site = None;
        #[cfg(target_os = "linux")]
        self.previews.clear();
    }
}

impl Drop for Media {
    fn drop(&mut self) {
        self.clear();
    }
}

#[cfg(test)]
mod tests;
