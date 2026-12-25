//! Whole files of the user's workspace in Jarvis Web: sent, fetched and renamed.
use std::{sync::atomic::AtomicBool, time::Duration};

use serde_json::{Value, json};

use crate::{
    Gateway,
    http::{self, Budget, Failure, Result},
    tools::{answer, failure, invalid_args},
    workspace::{composed, valid_path},
};

/// How long a file may take on its way.
const PATIENCE: Duration = Duration::from_secs(600);
const OLD_SERVER: &str = "This Jarvis server is too old to take files of every kind. Text files can be saved there with workspace_write.";
const TAKEN: &str =
    "There is a file with that name in Jarvis Web, and nothing was replaced. Give another name.";

impl Gateway {
    /// Saves a file of this computer as a new file in Jarvis Web.
    pub fn send_file(&self, path: &str, data: &[u8], cancel: &AtomicBool) -> Value {
        self.sent(&composed(path), data, cancel)
            .unwrap_or_else(|error| self.refused(error, true))
    }

    fn sent(&self, path: &str, data: &[u8], cancel: &AtomicBool) -> Result<Value> {
        if !valid_path(path) {
            return Err(invalid_args());
        }
        let budget = Budget::new(cancel, PATIENCE);
        let route = self.route_of("upload", path)?;
        let receipt = self
            .session
            .send_bytes(&route, data, budget)
            .and_then(|response| http::object(response, budget))
            .map_err(|mut error| {
                if matches!(error.status, 404 | 405) && error.message.starts_with("Gateway") {
                    error.message = OLD_SERVER.into();
                } else if error.status == 409 {
                    // Else the model is told to read the file, which would not help.
                    (error.status, error.message) = (400, TAKEN.into());
                }
                error
            })?;
        // An archive is kept without the programs in it, so it has another size there.
        let left_out = receipt["note"].as_str();
        let is_whole = receipt["size"].as_u64() == Some(data.len() as u64);
        if receipt["path"] != path || !(is_whole || left_out.is_some()) {
            return Err(Failure::invalid());
        }
        let mut result = answer(true, "", "tool_status");
        result["path"] = json!(path);
        result["acted"] = json!(true);
        if let Some(note) = left_out {
            result["note"] = json!(note);
            result["bytes"] = receipt["size"].clone();
        }
        Ok(result)
    }

    /// The bytes of a file in Jarvis Web, `most` of them at most.
    pub fn fetch_whole(
        &self,
        path: &str,
        most: usize,
        cancel: &AtomicBool,
    ) -> std::result::Result<Vec<u8>, Value> {
        let fetch = || {
            if !valid_path(path) {
                return Err(invalid_args());
            }
            let budget = Budget::new(cancel, PATIENCE);
            let route = self.route_of("download", path)?;
            let response = self.session.open("GET", &route, &Value::Null, budget)?;
            http::read_up_to(response, budget, most)
        };
        fetch().map_err(|error| self.refused(error, false))
    }

    pub(crate) fn rename(&self, path: &str, name: &str, cancel: &AtomicBool) -> Result<Value> {
        if !valid_path(name) || name.contains('/') {
            return Err(Failure::new(
                "invalid",
                "Give only the new name, without a folder. A rename leaves the file in its folder.",
            ));
        }
        let folder = path.rsplit_once('/').map_or("", |(folder, _)| folder);
        let listed = self.fetch_file("files", folder, cancel)?;
        let entries = listed["entries"].as_array().ok_or_else(Failure::invalid)?;
        let entry = entries
            .iter()
            .find(|entry| entry["path"].as_str().map(composed) == Some(composed(path)))
            .ok_or_else(|| {
                let why = if listed["truncated"] == true {
                    "The folder in Jarvis Web holds too many files to find this one."
                } else {
                    "There is no such file in Jarvis Web."
                };
                Failure::new("invalid", why)
            })?;
        if entry["kind"] == "dir" {
            return Err(Failure::new(
                "invalid",
                "Only files can get another name in Jarvis Web, not folders.",
            ));
        }
        let body = json!({"path":entry["path"],"name":name,"revision":entry["revision"]});
        let receipt = self
            .session
            .json("POST", "/gateway/v1/workspace/rename", &body, cancel)?;
        let new = receipt["path"].as_str().ok_or_else(Failure::invalid)?;
        let mut result = answer(
            true,
            format!("Renamed remote {path} to {new}."),
            "tool_status",
        );
        result["path"] = json!(new);
        Ok(result)
    }

    fn refused(&self, error: Failure, action: bool) -> Value {
        failure(error, "workspace_copy", "file", action, false)
    }
}
