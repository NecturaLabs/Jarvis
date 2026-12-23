//! What Jarvis says of itself, and its own settings files as the model reads them.
//!
//! `about_jarvis` answers from the settings and the model server's run config. Of a person in Jarvis Web
//! it is never told more than [`Web`] holds, which is what the page's Diagnostics shows. `read_jarvis_file`
//! reads one of a few files by its name. Which path a name has is worked out here ([`files`]), and no path
//! comes from the model.

mod about;
mod files;
mod hide;
mod told;

use serde::{Deserialize, de::DeserializeOwned};
use serde_json::{Value, json};

pub use about::{Here, Web};
pub use files::{Files, Unread};

/// Who asks `about_jarvis`.
#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum About {
    /// Somebody in Jarvis Web, its owner too.
    Web(Web),
    /// The user of this computer.
    Here(Box<Here>),
}

#[derive(Deserialize)]
struct Read {
    file: String,
    section: Option<String>,
}

pub fn knows(name: &str) -> bool {
    ["about_jarvis", "read_jarvis_file"].contains(&name)
}

/// Does one call, and nothing when Python must. It waits for the disk and changes nothing.
pub fn call(name: &str, args: Value, setting: Value) -> Option<Value> {
    match name {
        "about_jarvis" => {
            let said = match from(setting)? {
                About::Web(web) => web.said(),
                About::Here(here) => here.said()?,
            };
            Some(json!({"done": said}))
        }
        "read_jarvis_file" => {
            let Read { file, section } = from(args)?;
            let files: Files = from(setting)?;
            Some(match files.read(&file, &section.unwrap_or_default()) {
                Ok(text) => json!({"done": text}),
                Err(Unread { why, is_data }) => {
                    json!({"failed": {"kind": "operation", "text": why, "is_data": is_data}})
                }
            })
        }
        _ => None,
    }
}

fn from<T: DeserializeOwned>(value: Value) -> Option<T> {
    serde_json::from_value(value).ok()
}
