//! What the terminal client asks with its computer's access token: `webchat/gateway*.py` in Rust.
//!
//! A cookie counts for nothing here, and a page of a browser never gets a token. Each request is
//! let in by the computer's sign-in and by how its account stands now.

use std::time::Duration;

use http::StatusCode;
use jarvis_contracts::Json;
use serde_json::json;

use super::{Answer, Api, Asked, MAINTENANCE, Route, Said, files, is_bare};
use crate::{store::devices::Holder, told};

const PREFIX: &str = "/gateway/v1/";
pub const USAGE: &str = "/gateway/v1/usage";
pub const DELETE_IF_CURRENT: &str = "/gateway/v1/workspace/delete-if-current";
/// A file of 50 MB as Base64, and what is around it.
pub const LARGEST_BODY: usize = 68 * 1024 * 1024;
/// Bytes a second that a slow line still sends.
const SLOWEST: usize = 128 * 1024;
const TEXTS: Json = jarvis_contracts::TEXTS.at("gateway");

/// Whether an account may use Jarvis from a computer now.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Standing {
    Ok,
    /// It is no longer approved.
    Revoked,
    /// The terms changed since it accepted them.
    Terms,
    Maintenance,
    Paused,
}

/// Whether `path` is of the gateway.
pub fn is_of_it(path: &str) -> bool {
    path.starts_with(PREFIX)
}

/// How long a body of `length` bytes may take.
pub fn time_for_body(length: usize) -> Duration {
    Duration::from_secs(15 + (length / SLOWEST) as u64)
}

pub fn route(is_post: bool, path: &str) -> Option<Route> {
    let name = path.strip_prefix(PREFIX)?;
    Some(Route::Computer(match (is_post, name) {
        (false, "usage") => Api::own_usage,
        (false, "workspace/files") => |api, asked, profile| api.files(asked, profile, true),
        (false, "workspace/file") => |api, asked, profile| api.files(asked, profile, false),
        (false, "workspace/download") => Api::download,
        (true, "workspace/create") => Api::create_file,
        (true, "workspace/update") => Api::update_file,
        (true, "workspace/rename") => Api::rename_file,
        (true, "workspace/delete" | "workspace/delete-if-current") => Api::delete_file,
        _ => return None,
    }))
}

impl Api {
    /// How an account stands, in the order the reasons are told.
    pub(super) fn standing(&self, profile: &str) -> anyhow::Result<Standing> {
        Ok(if !self.access.approved(profile)? {
            Standing::Revoked
        } else if !self.consent.accepted(profile)? {
            Standing::Terms
        } else if self.turns_away(profile)? {
            Standing::Maintenance
        } else if self.usage.paused(profile)? {
            Standing::Paused
        } else {
            Standing::Ok
        })
    }

    /// Whether the computer with this access token may ask for something now.
    pub(super) fn may_use(&self, access: &str) -> anyhow::Result<bool> {
        Ok(match self.devices.check(access)? {
            Some(computer) => self.standing(&computer.profile)? == Standing::Ok,
            None => false,
        })
    }

    /// The computer that asks, or why it gets nothing.
    pub(super) fn computer(&self, asked: &Asked<'_>) -> anyhow::Result<Result<Holder, Said>> {
        let Some(computer) = self.devices.check(&asked.call.bearer)? else {
            let words = TEXTS.at("sign_in").words();
            let mut said = refused(asked, StatusCode::UNAUTHORIZED, "invalid_token", words);
            let why = "Bearer error=\"invalid_token\"".to_owned();
            said.extra.push(("WWW-Authenticate", why));
            return Ok(Err(for_a_page(asked, said)));
        };
        asked.account.get_or_init(|| computer.profile.clone());
        let (status, kind, words) = match self.standing(&computer.profile)? {
            Standing::Ok => return Ok(Ok(computer)),
            Standing::Revoked => {
                self.devices.end(&computer.id)?;
                let words = TEXTS.at("revoked").words();
                (StatusCode::UNAUTHORIZED, "invalid_token", words)
            }
            Standing::Terms => (StatusCode::FORBIDDEN, "terms", TEXTS.at("terms").words()),
            Standing::Paused => (StatusCode::FORBIDDEN, "paused", TEXTS.at("paused").words()),
            Standing::Maintenance => (StatusCode::SERVICE_UNAVAILABLE, "maintenance", MAINTENANCE),
        };
        let said = refused(asked, status, kind, words);
        Ok(Err(for_a_page(asked, said)))
    }

    /// The account's tier and what it used, for `jarvis usage`.
    fn own_usage(&self, _: &Asked<'_>, profile: &str) -> Answer {
        let mut used = self.usage.of(profile, || self.access.is_owner(profile))?;
        used["warn_at"] = self.usage.limits.warn_at.into();
        Ok(Said::json(StatusCode::OK, &used))
    }
}

/// A refusal as `_workspace` sends one: a browser that was sent here keeps its page.
fn for_a_page(asked: &Asked<'_>, said: Said) -> Said {
    if is_bare(&asked.wanted.path) {
        said
    } else {
        files::shown(asked, said)
    }
}

/// A refusal in the shape of an OpenAI server's, with its line in the log.
fn refused(asked: &Asked<'_>, status: StatusCode, kind: &'static str, words: &str) -> Said {
    told::refused(asked.request, asked.account.get(), "gateway-call", kind);
    Said::json(status, &json!({"error": {"message": words, "type": kind}}))
}
