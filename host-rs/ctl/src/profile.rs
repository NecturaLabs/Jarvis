//! Which profile a command runs in: `live`, or `sandbox`, with folders of its own inside live's
//! (ADR 0043).

use std::path::Path;

use jarvis_services::{
    Place,
    profiles::{self, SANDBOX},
};
use jarvis_settings::folders::Folders;

pub use jarvis_services::profiles::name;

/// The folders of the profile the user chose. `None` for Python: it leaves a sandbox that holds a
/// link, and says so.
pub fn place(python: &Path) -> Option<Place> {
    let folders = Folders::of_user()?;
    let live = Place::new(&folders, false, python)?;
    if profiles::chosen(&live) != SANDBOX {
        return Some(live);
    }
    let sandbox = Place::new(&folders, true, python)?;
    profiles::link(&sandbox).is_none().then_some(sandbox)
}
