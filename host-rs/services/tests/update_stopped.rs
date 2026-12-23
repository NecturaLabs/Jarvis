//! What a signal does to an update of Jarvis: the program that runs ends, and all goes back. It is a
//! test program of its own, for a signal is for the whole of one.

mod held;
mod laid_out;
mod updating;

use serde_json::{Value, json};
use updating::{go, lay_out};

#[test]
fn an_update_that_is_stopped_goes_back() {
    for signal in ["INT", "TERM", "HUP"] {
        let home = tempfile::tempdir().unwrap();
        let case = json!({
            "asked": ["apply"],
            "units": {"jarvis.service": "active", "jarvis-strata.service": "inactive"},
            "at": {"python health.1": format!("kill -{signal} $PPID; exec sleep 20")},
        });
        let home = home.path().to_str().unwrap();
        lay_out(home, &case, &Value::Null);
        let got = go(home, &case);
        assert_eq!(got["code"], 1);
        let err = "jarvis: update failed (interrupted)\njarvis: restored db2029e11280\n";
        assert_eq!(got["err"], err, "{signal}");
        assert_eq!(got["marker"], "old\n");
        assert_eq!(got["left"]["jarvis.service"], "active");
        assert_eq!(got["left"]["jarvis-strata.service"], "inactive");
        assert_eq!(got["audited"][0]["result"], "rolled back");
    }
}
