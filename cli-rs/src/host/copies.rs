//! `workspace_copy`: the file is read or saved by the rules for local files, and sent or fetched by
//! the gateway.
use std::sync::atomic::AtomicBool;

use jarvis_local::copies::LARGEST;
use serde_json::{Value, json};

use super::Client;

/// The new file: `to`, a folder that ends with `/` and the old name, or only the old name.
fn place(from: &str, to: Option<&str>) -> String {
    let separators: &[char] = if cfg!(windows) { &['/', '\\'] } else { &['/'] };
    let name = from.trim_end_matches(separators);
    let name = name.rsplit(separators).next().unwrap_or(name);
    match to {
        None | Some("") => name.to_owned(),
        Some(folder) if folder.ends_with(separators) => format!("{folder}{name}"),
        Some(file) => file.to_owned(),
    }
}

impl Client {
    pub(super) fn copy(
        &mut self,
        args: &Value,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Value {
        let from = args["from"].as_str().unwrap_or_default();
        let to = place(from, args["to"].as_str());
        let done = if args["direction"] == "to_web" {
            self.local
                .copy_out(from, cancel, approve)
                .map(|data| (self.gateway.send_file(&to, &data, cancel), data.len()))
        } else {
            self.local.copy_fits(&to, cancel, approve).and_then(|()| {
                let data = self.gateway.fetch_whole(from, LARGEST, cancel)?;
                let size = data.len();
                Ok((self.local.copy_in(&to, data, cancel), size))
            })
        };
        match done {
            Ok((mut result, size)) if result["ok"] == true => {
                let place = if args["direction"] == "to_web" {
                    "Jarvis Web"
                } else {
                    "this computer"
                };
                let path = result["path"].as_str().unwrap_or(&to);
                let size = result["bytes"].as_u64().unwrap_or(size as u64);
                let note = result["note"].as_str().map(|note| format!(" {note}"));
                let note = note.unwrap_or_default();
                result["text"] = json!(format!("Copied to {place}: {path} ({size} bytes).{note}"));
                result["origin"] = json!("tool_status");
                result["dispatched"] = json!(true);
                result
            }
            Ok((refused, _)) | Err(refused) => refused,
        }
    }
}

#[test]
fn a_copy_keeps_its_name_unless_another_is_given() {
    assert_eq!(place("docs/garden.pdf", None), "garden.pdf");
    assert_eq!(place("garden.pdf", Some("plans/")), "plans/garden.pdf");
    assert_eq!(place("a/garden.pdf", Some("plans/b.pdf")), "plans/b.pdf");
    #[cfg(windows)]
    assert_eq!(place(r"C:\a\garden.pdf", None), "garden.pdf");
}
