//! Which profile a command runs in: `live`, or `sandbox`, with folders of its own inside live's
//! (ADR 0043).

use std::{fs, path::Path};

use jarvis_services::Place;
use jarvis_settings::{folders::Folders, words::strip};

const LIVE: &str = "live";
const SANDBOX: &str = "sandbox";

/// The folders of the profile the user chose. `None` for Python: it leaves a sandbox that holds a
/// link, and says so.
pub fn place(python: &Path) -> Option<Place> {
    let folders = Folders::of_user()?;
    let live = Place::new(&folders, false, python)?;
    let chosen = fs::read_to_string(format!("{}/profile", live.state));
    if !chosen.is_ok_and(|chosen| strip(&chosen) == SANDBOX) {
        return Some(live);
    }
    let sandbox = Place::new(&folders, true, python)?;
    let own = [&sandbox.config, &sandbox.state];
    let is_apart = own.iter().all(|folder| !holds_a_link(Path::new(folder)));
    is_apart.then_some(sandbox)
}

pub fn name(place: &Place) -> &'static str {
    if place.sandbox { SANDBOX } else { LIVE }
}

/// Where live keeps what both profiles have, such as the Spotify login.
pub fn live_state(place: &Place) -> String {
    match place.sandbox {
        true => {
            let folder = place.state.strip_suffix(SANDBOX).unwrap_or(&place.state);
            folder.trim_end_matches('/').to_owned()
        }
        false => place.state.clone(),
    }
}

/// Whether a folder is a link or holds one: what is written through it lands elsewhere, maybe in
/// live's folders. One that cannot be read holds nothing to follow.
fn holds_a_link(folder: &Path) -> bool {
    if folder.is_symlink() {
        return true;
    }
    let mut ahead = vec![folder.to_owned()];
    while let Some(folder) = ahead.pop() {
        for entry in fs::read_dir(folder).into_iter().flatten().flatten() {
            match entry.file_type() {
                Ok(kind) if kind.is_symlink() => return true,
                Ok(kind) if kind.is_dir() => ahead.push(entry.path()),
                _ => {}
            }
        }
    }
    false
}
