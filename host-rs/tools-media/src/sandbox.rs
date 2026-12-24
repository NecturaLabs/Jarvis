//! What every sandbox here starts with: a scope with its caps, and a view of the system's programs
//! without a network, a home or anything of the user's.

use std::{path::Path, time::Duration};

use jarvis_local::layout::{self, Place};
use jarvis_system::scope::SYSTEMD_RUN;

use crate::facts::FACTS;

/// What a scope is named for and may use.
pub struct Caps {
    pub what: &'static str,
    pub tasks: u32,
    pub limit: Duration,
}

/// The programs of the system below `root`, read-only, and empty folders in place of the rest.
pub fn system(root: &Path) -> Vec<String> {
    let mut all = ["--ro-bind", "/usr", "/usr"].map(String::from).to_vec();
    all.extend(places(root, &["/bin", "/lib", "/lib64"]));
    all.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"].map(String::from));
    all
}

/// What the system has at these places, beside its /usr.
pub fn places(root: &Path, names: &[&str]) -> Vec<String> {
    let places = layout::places(root, names, &["/usr"]);
    let options = places.iter().flat_map(Place::options);
    options
        .map(|option| option.to_string_lossy().into_owned())
        .collect()
}

/// The start of a command line, up to what the sandbox is to show.
pub fn start(unit: &str, caps: &Caps) -> Vec<String> {
    let mut command: Vec<String> = [
        SYSTEMD_RUN,
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "--expand-environment=no",
    ]
    .map(String::from)
    .into();
    command.push(format!("--unit={unit}"));
    command.push(format!("--description={}", caps.what));
    let most_s = caps.limit.as_secs_f64().ceil() + 60.0; // even if Jarvis is gone
    for cap in [
        format!("MemoryMax={}", FACTS.limits.memory),
        "MemorySwapMax=0".into(),
        format!("TasksMax={}", caps.tasks),
        "CPUWeight=20".into(), // a game or a request beside it comes first
        format!("RuntimeMaxSec={most_s}"),
    ] {
        command.extend(["-p".into(), cap]);
    }
    command.extend(
        [
            "--",
            "/usr/bin/setpriv",
            "--no-new-privs",
            "/usr/bin/bwrap",
            "--unshare-all", // the network too: only a loopback of its own
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--setenv",
            "PATH",
            "/usr/bin",
        ]
        .map(String::from),
    );
    command
}
