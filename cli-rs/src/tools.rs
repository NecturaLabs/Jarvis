//! The `tools` command, and the tools the settings switch off.
use crate::{Profile, Reply};
pub use jarvis_engine::tools::{CATALOG, document, documents_allowed, local, lookup, media};
use serde_json::json;

const ORDER: &str = "use_tools todo_write remember list_files read_guide preview_open preview_inspect preview_interact preview_close read_file search_files write_file run_command command_output stop_command calculate time_now weather disk_health web_search web_read reddit_search reddit_read spotify_play spotify_pause spotify_resume spotify_seek spotify_next spotify_previous spotify_set_volume spotify_change_volume spotify_shuffle spotify_repeat spotify_queue spotify_like spotify_playlists spotify_now_playing workspace_list workspace_read workspace_write workspace_delete workspace_copy workspace_rename artifact_create artifact_update artifact_list artifact_delete site_list site_change redact_xlsx redact_docx edit_document create_document redact_pdf";

/// Whether this computer has what a preview or document tool needs.
pub fn available(media: &jarvis_media::Media, name: &str) -> bool {
    if document(name) {
        jarvis_documents::available(name)
    } else {
        media.available(name)
    }
}
pub fn listing(p: &Profile, read_only: bool) -> Reply {
    let settings = p.agent();
    let documents = documents_allowed(&settings);
    let browser = std::env::current_dir()
        .ok()
        .is_some_and(|root| jarvis_media::Media::new(root).available("preview_open"));
    let mut names: Vec<_> = ORDER
        .split_whitespace()
        .filter(|name| {
            let op = lookup(name).expect("declared CLI tool");
            if settings.denies(name)
                || read_only && (op["effect"] == true || name.starts_with("preview_"))
            {
                return false;
            }
            if settings.denies("use_tools") && op["group"] != "core" {
                return false;
            }
            if document(name) && (!documents || !jarvis_documents::available(name)) {
                return false;
            }
            if name.starts_with("preview_") && (!browser || settings.denies("preview_open")) {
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
