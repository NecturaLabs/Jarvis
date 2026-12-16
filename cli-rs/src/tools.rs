//! One catalog for discovery, model schema selection and dispatch checks.
use crate::{Profile, Reply};
use serde_json::{Value, json};
use std::{path::Path, sync::LazyLock};

pub static CATALOG: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../contracts/catalog.json")).expect("checked tool catalog")
});
const ORDER: &str = "use_tools todo_write list_files read_guide preview_open preview_inspect preview_interact preview_close read_file search_files write_file run_command calculate web_search web_read reddit_search reddit_read spotify_play spotify_pause spotify_resume spotify_seek spotify_next spotify_previous spotify_set_volume spotify_change_volume spotify_shuffle spotify_repeat spotify_queue spotify_like spotify_playlists spotify_now_playing workspace_list workspace_read workspace_write workspace_delete artifact_create artifact_update artifact_list artifact_delete redact_xlsx redact_docx edit_document create_document redact_pdf";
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
fn pdf_available() -> bool {
    cfg!(target_os = "linux")
        && ["pdftotext", "pdftoppm", "pdfimages", "prlimit", "bwrap"]
            .iter()
            .all(|s| Path::new("/usr/bin").join(s).is_file())
}
pub fn listing(p: &Profile, read_only: bool) -> Reply {
    let documents = !["read_file", "write_file", "run_command"]
        .iter()
        .any(|op| denied(p, op));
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
            if !documents && (name.ends_with("_document") || name.starts_with("redact_")) {
                return false;
            }
            if name.starts_with("preview_") {
                return false;
            }
            *name != "redact_pdf" || pdf_available()
        })
        .collect();
    if names
        .iter()
        .all(|name| lookup(name).unwrap()["group"] == "core")
    {
        names.retain(|s| *s != "use_tools");
    }
    Reply::fields(
        0,
        names.join("\n"),
        json!({"count":names.len(),"tools":names}),
    )
}
