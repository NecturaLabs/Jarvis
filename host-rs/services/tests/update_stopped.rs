//! What a signal does to an update of Jarvis: the program that runs ends, and what the update had
//! stopped runs again. It is a test program of its own, for a signal is for the whole of one, and
//! the cases go one after the other. `contracts/cases/stopped-updates.json` has them, recorded from
//! Python.

mod compared;
mod held;
mod laid_out;
mod updating;

use std::sync::Arc;

use compared::wrong;
use serde_json::{Value, json};
use signal_hook::{
    consts::{SIGHUP, SIGINT, SIGTERM},
    flag,
};
use updating::{go, lay_out};

/// Python does not take a closed terminal for a stop, so this one is not recorded.
fn a_closed_terminal() -> Value {
    json!({
        "about": "a closed terminal",
        "asked": ["apply"],
        "units": {"jarvis.service": "active", "jarvis-strata.service": "inactive"},
        "at": {"jarvis-ctl health.1": "kill -HUP $PPID; exec sleep 20"},
    })
}

/// What a second stop does while the first is undone: nothing. In Python only SIGTERM is so patient.
fn stopped_again(signal: &str) -> Value {
    json!({
        "about": format!("a second {signal} while it goes back"),
        "asked": ["apply"],
        "units": {"jarvis.service": "active", "jarvis-strata.service": "inactive"},
        "at": {
            "jarvis-ctl health.1": format!("kill -{signal} $PPID; exec sleep 20"),
            "uv sync --locked.2": format!("kill -{signal} $PPID"),
        },
    })
}

/// systemd stops every program of the timer's job at once, and the one that runs may end first.
fn ended_with_it() -> Value {
    json!({
        "about": "a program that ends before the signal is heard",
        "asked": ["apply"],
        "units": {"jarvis.service": "active", "jarvis-strata.service": "inactive"},
        "at": {"jarvis-ctl health.1": "{ sleep 0.05; kill -TERM $PPID; } >/dev/null 2>&1 & exit 1"},
    })
}

/// Ctrl+C goes to the whole group of a program. While things go back, no program is in that group.
fn out_of_reach() -> Value {
    json!({
        "about": "the group of a program that puts something back",
        "asked": ["apply"],
        "units": {"jarvis.service": "active", "jarvis-strata.service": "inactive"},
        "at": {
            "jarvis-ctl health.1": "kill -INT $PPID; exec sleep 20",
            "uv sync --locked.2": "\
                read -r _ _ _ _ own _ </proc/$$/stat; read -r _ _ _ _ group _ </proc/$PPID/stat; \
                [ \"$own\" != \"$group\" ] || exit 1",
        },
    })
}

#[test]
fn an_update_that_is_stopped_leaves_nothing_off() {
    // A shell has a job behind it ignore Ctrl+C, and the tests may be such a job.
    for signal in [SIGINT, SIGTERM, SIGHUP] {
        flag::register(signal, Arc::default()).unwrap();
    }
    let cases: Value = serde_json::from_str(include_str!(
        "../../../contracts/cases/stopped-updates.json"
    ))
    .unwrap();
    let all = cases["cases"].as_array().unwrap().iter();
    let wrong: Vec<_> = all.flat_map(|case| wrong(case, &cases["runs"])).collect();
    assert!(wrong.is_empty(), "{}", wrong.join("\n\n"));
    for case in [
        a_closed_terminal(),
        stopped_again("INT"),
        stopped_again("TERM"),
        ended_with_it(),
        out_of_reach(),
    ] {
        let home = tempfile::tempdir().unwrap();
        let home = home.path().to_str().unwrap();
        lay_out(home, &case, &Value::Null);
        let got = go(home, &case);
        assert_eq!(got["code"], 130, "{case}");
        let err = "jarvis: update failed (interrupted)\njarvis: restored db2029e11280\n";
        assert_eq!(got["err"], err, "{case}");
        assert_eq!(got["marker"], "old\n");
        assert_eq!(got["left"]["jarvis.service"], "active");
        assert_eq!(got["left"]["jarvis-strata.service"], "inactive");
        assert_eq!(got["audited"][0]["result"], "rolled back");
    }
}
