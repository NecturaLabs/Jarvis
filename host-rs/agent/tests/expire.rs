//! What is deleted once it is older than the user wants it kept, and what never is.

mod home;

use std::{
    fs::{self, File},
    os::unix::fs::symlink,
    path::Path,
    time::{Duration, SystemTime},
};

use home::Home;
use jarvis_agent::expire::expire;
use serde_json::json;

/// What a link leads to is not Jarvis's, wherever on the way to it the link is.
#[test]
fn nothing_behind_a_link_is_deleted() {
    let home = Home::new("");
    let (state, away) = (
        Path::new(&home.place.state),
        home.folder.path().join("away"),
    );
    let session = "acp-sessions/jarvis-0123456789ab.json";
    let picture = "sandbox/transcripts/pictures/a.png";
    let now = SystemTime::now();
    for file in [session, picture] {
        for folder in [state, &away] {
            fs::create_dir_all(folder.join(file).parent().unwrap()).unwrap();
        }
        let old = File::create(away.join(file)).unwrap();
        old.set_modified(now - Duration::from_secs(40 * 86_400))
            .unwrap();
    }
    for link in ["acp-sessions", "sandbox"] {
        fs::rename(state.join(link), home.folder.path().join(link)).unwrap();
        symlink(away.join(link), state.join(link)).unwrap();
    }
    let gone = expire(&home.place, &json!({"keep_days": 30}), now);
    assert_eq!(gone, 0);
    assert!(away.join(session).exists() && away.join(picture).exists());

    // The same where there is no link.
    fs::remove_file(state.join("sandbox")).unwrap();
    fs::rename(away.join("sandbox"), state.join("sandbox")).unwrap();
    assert_eq!(expire(&home.place, &json!({"keep_days": 30}), now), 1);
}

#[test]
fn what_is_older_than_the_days_kept_goes_and_without_days_all_stays() {
    let now = SystemTime::now();
    for (days, stay) in [(30, [false, true]), (0, [true, true])] {
        let home = Home::new("");
        let kept = Path::new(&home.place.state).join("recordings");
        fs::create_dir_all(&kept).unwrap();
        let files = [31, 29].map(|age| {
            let file = kept.join(format!("output-{age}.wav"));
            let then = now - Duration::from_secs(age * 86_400);
            File::create(&file).unwrap().set_modified(then).unwrap();
            file
        });
        expire(&home.place, &json!({"keep_days": days}), now);
        assert_eq!(files.map(|file| file.exists()), stay, "{days} days");
    }
}
