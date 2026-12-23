//! Which profile a command runs in: `live`, or `sandbox`, with folders of its own inside live's
//! (ADR 0043).

use jarvis_services::Place;

const LIVE: &str = "live";
const SANDBOX: &str = "sandbox";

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
