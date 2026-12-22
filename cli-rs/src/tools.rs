//! One catalog for discovery, model schema selection and dispatch checks.
use crate::{Profile, Reply};
use serde_json::{Value, json};
use std::sync::LazyLock;

pub static CATALOG: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../contracts/catalog.json")).expect("checked tool catalog")
});
const ORDER: &str = "use_tools todo_write remember list_files read_guide preview_open preview_inspect preview_interact preview_close read_file search_files write_file run_command calculate time_now weather web_search web_read reddit_search reddit_read spotify_play spotify_pause spotify_resume spotify_seek spotify_next spotify_previous spotify_set_volume spotify_change_volume spotify_shuffle spotify_repeat spotify_queue spotify_like spotify_playlists spotify_now_playing workspace_list workspace_read workspace_write workspace_delete artifact_create artifact_update artifact_list artifact_delete site_list site_change redact_xlsx redact_docx edit_document create_document redact_pdf";
pub fn lookup(name: &str) -> Option<&'static Value> {
    CATALOG["tools"]
        .as_array()?
        .iter()
        .find(|tool| tool["schema"]["function"]["name"] == name)
}
pub fn denied(p: &Profile, op: &str) -> bool {
    p.setting("boundaries", "classes")
        .and_then(|v| v.get(op))
        .and_then(|v| v.as_str())
        == Some("deny")
}
pub fn media(name: &str) -> bool {
    name.starts_with("preview_") || name == "serve_site"
}
pub fn document(name: &str) -> bool {
    name.starts_with("redact_") || name.ends_with("_document")
}
fn documents_allowed(p: &Profile) -> bool {
    !["read_file", "write_file", "run_command"]
        .iter()
        .any(|op| denied(p, op))
}
pub fn listing(p: &Profile, read_only: bool) -> Reply {
    let documents = documents_allowed(p);
    let browser = std::env::current_dir()
        .ok()
        .is_some_and(|root| jarvis_media::Media::new(root).available("preview_open"));
    let mut names: Vec<_> = ORDER
        .split_whitespace()
        .filter(|name| {
            let op = lookup(name).expect("declared CLI tool");
            if denied(p, name)
                || read_only && (op["effect"] == true || name.starts_with("preview_"))
            {
                return false;
            }
            if denied(p, "use_tools") && op["group"] != "core" {
                return false;
            }
            if document(name) && (!documents || !jarvis_documents::available(name)) {
                return false;
            }
            if name.starts_with("preview_") && (!browser || denied(p, "preview_open")) {
                return false;
            }
            true
        })
        .collect();
    if names
        .iter()
        .all(|name| *name == "read_guide" || lookup(name).unwrap()["group"] == "core")
    {
        names.retain(|s| *s != "use_tools");
    }
    Reply::fields(
        0,
        names.join("\n"),
        json!({"count":names.len(),"tools":names}),
    )
}

/// Validate the advertised subset of JSON Schema before a call can reach a handler.
pub fn valid(spec: &Value, value: &Value) -> bool {
    if let Some(items) = spec["enum"].as_array()
        && !items.contains(value)
    {
        return false;
    }
    let size = |n: usize, lo: &str, hi: &str| {
        n >= spec[lo].as_u64().unwrap_or_default() as usize
            && n <= spec[hi].as_u64().unwrap_or(u64::MAX) as usize
    };
    match spec["type"].as_str() {
        Some("object") => value.as_object().is_some_and(|map| {
            spec["required"]
                .as_array()
                .into_iter()
                .flatten()
                .all(|k| k.as_str().is_some_and(|s| map.contains_key(s)))
                && map.iter().all(|(k, v)| {
                    spec["properties"]
                        .get(k)
                        .is_some_and(|child| valid(child, v))
                })
        }),
        Some("array") => value.as_array().is_some_and(|items| {
            size(items.len(), "minItems", "maxItems")
                && items.iter().all(|item| valid(&spec["items"], item))
        }),
        Some("string") => value.as_str().is_some_and(|s| {
            !s.contains('\0')
                && size(s.chars().count(), "minLength", "maxLength")
                && spec["pattern"].as_str().is_none_or(|pat| {
                    regex::Regex::new(&format!(r"\A(?:{pat})\z")).is_ok_and(|re| re.is_match(s))
                })
        }),
        Some("integer") => value.as_i64().is_some_and(|n| {
            n >= spec["minimum"].as_i64().unwrap_or(i64::MIN)
                && n <= spec["maximum"].as_i64().unwrap_or(i64::MAX)
        }),
        Some("boolean") => value.is_boolean(),
        _ => false,
    }
}
pub fn schemas(
    p: &Profile,
    mode: &str,
    access: bool,
    channel: &str,
    helpers: &jarvis_media::Media,
    loaded: &[String],
) -> Vec<Value> {
    let editor = channel == "editor";
    let preview = access && !matches!(mode, "plan" | "read_only") && !denied(p, "preview_open");
    let mut active = Vec::new();
    let mut groups = Vec::new();
    let mut deferred = Vec::new();
    for tool in CATALOG["tools"].as_array().unwrap() {
        let name = tool["schema"]["function"]["name"].as_str().unwrap();
        let group = tool["group"].as_str().unwrap();
        if name == "use_tools" || denied(p, name) {
            continue;
        }
        if matches!(mode, "plan" | "read_only") && tool["effect"] == true {
            continue;
        }
        // Its notes reach every later chat, so only the user's own chat can add one.
        if name == "remember" && channel != "interactive" {
            continue;
        }
        if !access
            && matches!(
                name,
                "list_files"
                    | "read_guide"
                    | "read_file"
                    | "write_file"
                    | "search_files"
                    | "run_command"
            )
        {
            continue;
        }
        if media(name)
            && (!preview
                || !helpers.available(name)
                || name == "serve_site" && (channel != "interactive" || denied(p, "run_command")))
            || document(name)
                && (editor
                    || !access
                    || !documents_allowed(p)
                    || !jarvis_documents::available(name))
        {
            continue;
        }
        // Direct discovery still requires permission to load optional tools.
        if group == "core" || (name == "read_guide" && !denied(p, "use_tools")) {
            active.push(tool["schema"].clone());
        } else if !denied(p, "use_tools") {
            if !groups.contains(&group) {
                groups.push(group);
            }
            if loaded.iter().any(|s| s == group) {
                deferred.push(tool["schema"].clone());
            }
        }
    }
    if !groups.is_empty() {
        let mut loader = lookup("use_tools").unwrap()["schema"].clone();
        let section = &mut loader["function"]["parameters"]["properties"]["groups"];
        section["items"]["enum"] = json!(groups);
        section["maxItems"] = json!(groups.len());
        let mut description = String::from("Load optional tools before calling them.");
        for group in groups {
            let purpose = match group {
                "preview" => "Test a local page in an isolated browser",
                "music" => "Control Spotify",
                "workspace" => "Work with remote files only on request, not local project files",
                "artifacts" => "Manage remote documents",
                "sites" => "Publish and manage the user's sites on Jarvis Web",
                _ => "Load this group’s tools",
            };
            description.push_str(&format!(" {group}: {purpose}."));
        }
        loader["function"]["description"] = json!(description);
        active.push(loader);
    }
    active.extend(deferred);
    active
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn schema_rejects_invalid_calls_before_dispatch() {
        let check = |v: Value| {
            valid(
                &lookup("run_command").unwrap()["schema"]["function"]["parameters"],
                &v,
            )
        };
        assert!(check(json!({"mode":"check","command":"example"})));
        for value in [
            json!({}),
            json!({"command":"x","mode":"other"}),
            json!({"command":1}),
            json!({"command":"x","extra":true}),
        ] {
            assert!(!check(value));
        }
    }
}
