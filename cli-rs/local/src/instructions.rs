use crate::{Error, Folders, Local, Result, inert, storage};
use serde_json::{Value, json};
use std::path::Path;

fn preferences(folder: &Path) -> std::io::Result<String> {
    let Some((bytes, _)) = storage::absent(storage::read(&folder.join("AGENTS.md"), 8192))? else {
        return Ok(String::new());
    };
    let text = std::str::from_utf8(&bytes)
        .map_err(|_| storage::invalid())?
        .trim_start_matches('\u{feff}')
        .trim();
    if text.contains('\0') {
        return Err(storage::invalid());
    }
    if text.starts_with("<!--") && text.find("-->") == Some(text.len() - 3) {
        return Ok(String::new());
    }
    Ok(inert(text))
}

impl Local {
    /// Read only the client's own config and the exact, explicitly trusted project.
    pub fn preferences(&self) -> Value {
        let mut warnings = vec![];
        let mut load = |folder: &Path, kind: &str| {
            preferences(folder).unwrap_or_else(|_| {
                warnings.push(format!("Skipped unsafe or unreadable {kind} preferences."));
                String::new()
            })
        };
        let user = Folders::of_user()
            .map(|user| load(&user.config.join("jarvis"), "user"))
            .unwrap_or_default();
        let folder = self.root.join(".jarvis");
        let shut =
            self.protected(&self.root) || self.shut.holds(&self.root, &folder.join("AGENTS.md"));
        let project = if self.trusted() && !shut {
            let text = load(&folder, "project");
            if self.trusted() { text } else { String::new() }
        } else {
            String::new()
        };
        json!({"user":user,"project":project,"warnings":warnings})
    }

    /// Have the first file of a request that is read or written bring the notes of its project along.
    /// For a workspace that holds many projects, none of which the user was asked about.
    pub fn brings_notes(&mut self) {
        self.notes = true;
    }

    /// `.jarvis/AGENTS.md` nearest above `file`, and never outside the workspace or through a link. No
    /// text: there is one that is not read.
    pub(crate) fn notes_near(&self, file: &Path) -> Option<Value> {
        let folders = file.ancestors().skip(1);
        let mut folders = folders.take_while(|folder| folder.starts_with(&self.root));
        folders.find_map(|folder| {
            let folder = folder.join(".jarvis");
            let path = folder.join("AGENTS.md");
            if self.shut.holds(&self.root, &path) {
                return None;
            }
            let text = preferences(&folder)
                .map_or(Some(None), |text| (!text.is_empty()).then_some(Some(text)))?;
            let path = path.strip_prefix(&self.root).ok()?;
            Some(json!({"path":path.display().to_string(),"text":text}))
        })
    }
}

/// The text of a built-in guide. The argument check asks here too, so no second list can miss one.
pub fn guide(id: &str) -> Option<&'static str> {
    Some(match id {
        "project_repair" => include_str!("../guides/project_repair.md"),
        "security_guidance" => {
            jarvis_contracts::SECURITY_GUIDE
                .split_once("\n---\n")
                .expect("shipped skill has front matter")
                .1
        }
        "frontend_design" => include_str!("../guides/frontend_design.md"),
        "project_setup" => include_str!("../guides/project_setup.md"),
        "testing" => include_str!("../guides/testing.md"),
        "databases" => include_str!("../guides/databases.md"),
        "game_design" => include_str!("../guides/game_design.md"),
        "linting" => include_str!("../guides/linting.md"),
        "documentation" => include_str!("../guides/documentation.md"),
        "rendered_ui" => include_str!("../guides/rendered_ui.md"),
        _ => return None,
    })
}

pub fn read(args: &Value, budget: usize) -> Result<Value> {
    let Some(text) = args["id"].as_str().and_then(guide) else {
        return Err(Error::invalid("Choose a built-in guide."));
    };
    let mut parts = vec![text];
    if args["id"] == "frontend_design" {
        if matches!(args["target"].as_str(), Some("react" | "react_apple")) {
            parts.push(include_str!("../guides/react.md"));
        }
        if matches!(args["target"].as_str(), Some("apple" | "react_apple")) {
            parts.push(include_str!("../guides/apple.md"));
        }
    }
    // A new project gets its linter first. Told only where to read about it, the model chose its own.
    if args["id"] == "project_setup" {
        parts.push(include_str!("../guides/linting.md"));
    }
    let text = parts.join("\n");
    let text = text.trim_end();
    let offset = args["offset"].as_u64().unwrap_or(0) as usize;
    if offset >= text.chars().count() {
        return Err(Error::invalid("Guide has no more text."));
    }
    let end = offset + budget - 80;
    let page: String = text.chars().skip(offset).take(end - offset).collect();
    let more = end < text.chars().count();
    let note = if more {
        format!("Continue with offset={end}.")
    } else {
        String::new()
    };
    Ok(
        json!({"ok":true,"text":page,"note":note,"truncated":more,"next_offset":offset+page.chars().count()}),
    )
}
