//! Signed per-user releases for the native Jarvis CLI. See README.md.
pub mod bundle;
mod feed;
mod files;
mod install;
mod launcher;
mod user_path;
mod web;
pub use web::web_update;

use anyhow::{Context, Result};
pub use feed::handle_probe;
use install::{Current, Install};
pub use launcher::launch;
use std::{
    path::Path,
    thread::{self, JoinHandle},
};

/// Structured fields for the CLI's human and --agent replies.
pub struct Update {
    pub updated: bool,
    pub build: u64,
    pub message: String,
}

fn update(site: &Install, caller: &Current, offline: Option<&Path>) -> Result<Update> {
    let download = site
        .origin
        .download(&site.root, offline, Some(caller.high))?;
    if let Some(download) = download {
        let build = download.manifest.build;
        return Ok(Update {
            updated: true,
            build,
            message: site.update(caller, download)?,
        });
    }
    let build = site.verified(&caller.active)?.build;
    Ok(Update {
        updated: false,
        build,
        message: format!("No newer native release is available. Selected build {build}."),
    })
}

/// True only for the selected client under the managed installation.
pub fn managed() -> bool {
    Install::configured()
        .and_then(|site| site.running())
        .is_ok()
}

/// Manual update from a running managed client (for example, a chat command).
pub fn manual_update() -> Result<Update> {
    let site = Install::configured()?;
    update(&site, &site.running()?, None)
}

/// The client holds this handle for the duration of an interactive session.
pub struct PendingUpdate {
    site: Install,
    caller: Current,
    worker: JoinHandle<Result<Option<feed::Download>>>,
}

/// Start only for interactive chat with automatic updates enabled. A source
/// build, an unmanaged executable or a stale session makes no network request.
pub fn startup_update(ready: impl FnOnce(u64) + Send + 'static) -> Option<PendingUpdate> {
    let site = Install::configured().ok()?;
    let caller = site.running().ok()?;
    let copy = site.clone();
    let high = caller.high;
    let worker = thread::Builder::new()
        .name("jarvis-update".into())
        .spawn(move || {
            let result = copy.origin.download(&copy.root, None, Some(high))?;
            if let Some(download) = &result {
                ready(download.manifest.build);
            }
            Ok(result)
        })
        .ok()?;
    Some(PendingUpdate {
        site,
        caller,
        worker,
    })
}

impl PendingUpdate {
    /// Apply a completed verified download on chat exit. Never wait for a
    /// network transfer or print to the editor protocol stream.
    pub fn finish(self) -> Result<Option<String>> {
        if !self.worker.is_finished() {
            return Ok(None);
        }
        let result = self
            .worker
            .join()
            .ok()
            .context("native update check stopped")??;
        result
            .map(|download| self.site.update(&self.caller, download))
            .transpose()
    }
}

#[cfg(test)]
mod tests;
