//! What the tests share: their cases, a folder of their own and a stand-in for Hyprland.

#![allow(dead_code, reason = "each test uses some of it")]

use std::{
    collections::BTreeMap,
    env, fs,
    io::{Read as _, Write as _},
    os::unix::net::UnixListener,
    path::{Path, PathBuf},
    sync::atomic::{AtomicU32, Ordering},
    thread,
};

use serde::de::DeserializeOwned;
use serde_json::Value;

/// One call that nobody stops.
pub fn call(name: &str, args: Value, setting: Value) -> Option<Value> {
    jarvis_tools_desktop::call(name, args, setting, &|| false)
}

/// `contracts/cases/desktop.json`, or the file that `JARVIS_DESKTOP_CASES` names.
pub fn cases<T: DeserializeOwned>() -> T {
    let usual = || Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/cases/desktop.json");
    let file = env::var_os("JARVIS_DESKTOP_CASES").map_or_else(usual, PathBuf::from);
    serde_json::from_slice(&fs::read(file).unwrap()).unwrap()
}

/// A time from now, by the clock that also runs while the PC sleeps.
pub fn later(seconds: f64) -> f64 {
    let now = fs::read_to_string("/proc/uptime").unwrap();
    now.split(' ').next().unwrap().parse::<f64>().unwrap() + seconds
}

/// A folder with the files of a case, removed at the end.
pub struct Root(pub PathBuf);

impl Root {
    pub fn new(files: &BTreeMap<String, String>) -> Self {
        static MADE: AtomicU32 = AtomicU32::new(0);
        let made = MADE.fetch_add(1, Ordering::Relaxed);
        let name = format!("jarvis-tools-desktop-{}-{made}", std::process::id());
        let root = fs::canonicalize(env::temp_dir()).unwrap().join(name);
        fs::create_dir(&root).unwrap();
        for (name, content) in files {
            let path = root.join(name);
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(path, content.replace("<root>", root.to_str().unwrap())).unwrap();
        }
        Self(root)
    }

    pub fn places(&self, below: &[String]) -> Vec<PathBuf> {
        below.iter().map(|name| self.0.join(name)).collect()
    }
}

impl Drop for Root {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// Answers as Hyprland does: a list, and then the end of the connection.
pub fn hyprland(socket: &Path, clients: String, monitors: String) {
    let listener = UnixListener::bind(socket).unwrap();
    thread::spawn(move || {
        for stream in listener.incoming() {
            let mut stream = stream.unwrap();
            let mut asked = [0; 64];
            let size = stream.read(&mut asked).unwrap();
            let answer = match &asked[..size] {
                b"j/clients" => &clients,
                b"j/monitors" => &monitors,
                _ => "unknown request",
            };
            let _ = stream.write_all(answer.as_bytes());
        }
    });
}
