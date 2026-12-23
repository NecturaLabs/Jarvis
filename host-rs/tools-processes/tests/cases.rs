//! What is listed of a PC's processes, from the cases Python is held to as well
//! (`contracts/cases/processes.json`, `tests/test_process_cases.py`).

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    fs,
    io::{Read as _, Write as _},
    os::unix::{fs::symlink, net::UnixListener},
    path::{Path, PathBuf},
    thread,
};

use jarvis_tools_processes::call;
use serde::Deserialize;
use serde_json::{Value, json};

const USER: u32 = 1000;
const OWN: u32 = 900; // Jarvis's own process
const NOW: f64 = 1_010_000.0;
const STAT: &str = "cpu 1 2 3\nbtime 1000000\n";
const UNIT: &str = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/x.scope";

/// `tests/process_trees.py` reads the same form.
#[derive(Deserialize)]
struct Pc {
    about: String,
    processes: Vec<Process>,
    windows: Option<Vec<Value>>,
    asked: Vec<Asked>,
    stat: Option<String>,
    now: Option<f64>,
}

#[derive(Deserialize)]
struct Process {
    pid: u32,
    command: String,
    parent: u32,
    args: Option<Vec<String>>,
    exe: Option<String>,
    users: Option<[u32; 4]>,
    state: Option<String>,
    start: Option<u64>,
    cgroup: Option<String>,
    stat: Option<String>,
    status: Option<String>,
    #[serde(default)]
    flags: u64,
    #[serde(default)]
    used: [u64; 2],
    #[serde(default)]
    pages: u64,
}

#[derive(Deserialize)]
struct Asked {
    args: Value,
    #[serde(flatten)]
    answer: Value,
}

struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        let name = format!("jarvis-tools-processes-{}", std::process::id());
        let path = std::env::temp_dir().join(name);
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn write(one: &Process, folder: &Path) {
    let Process {
        pid,
        command,
        parent,
        flags,
        pages,
        used: [programs, kernel],
        ..
    } = one;
    let folder = folder.join(pid.to_string());
    fs::create_dir(&folder).unwrap();
    let state = one.state.as_deref().unwrap_or("S");
    let start = one.start.unwrap_or(500_000);
    let stat = format!(
        "{pid} ({command}) {state} {parent} 0 0 0 0 {flags} 0 0 0 0 {programs} {kernel} \
         0 0 0 0 0 0 {start}{}\n",
        " 0".repeat(30)
    );
    let users = one.users.unwrap_or([USER; 4]).map(|user| user.to_string());
    let status = format!("Name:\t{command}\nUid:\t{}\n", users.join("\t"));
    let itself = format!("/usr/bin/{command}");
    let args = one.args.clone().unwrap_or_else(|| vec![itself.clone()]);
    let args: String = args.iter().map(|word| format!("{word}\0")).collect();
    let files = [
        ("stat", one.stat.clone().unwrap_or(stat)),
        ("status", one.status.clone().unwrap_or(status)),
        ("cmdline", args),
        (
            "cgroup",
            format!("{}\n", one.cgroup.as_deref().unwrap_or(UNIT)),
        ),
        ("statm", format!("{} {pages} 0 0 0 0 0\n", pages * 2)),
    ];
    for (name, text) in files {
        fs::write(folder.join(name), text).unwrap();
    }
    symlink(one.exe.as_ref().unwrap_or(&itself), folder.join("exe")).unwrap();
}

/// Answers for `windows` as Hyprland does, or closes without an answer.
fn serve(windows: Option<Vec<Value>>, socket: &Path) {
    let server = UnixListener::bind(socket).unwrap();
    thread::spawn(move || {
        while let Ok((mut stream, _)) = server.accept() {
            let mut asked = [0; 9];
            stream.read_exact(&mut asked).unwrap();
            assert_eq!(&asked, b"j/clients");
            if let Some(windows) = &windows {
                let answer = serde_json::to_vec(windows).unwrap();
                stream.write_all(&answer).unwrap();
            }
        }
    });
}

#[test]
fn processes_are_listed_as_the_shared_cases_say() {
    let folder = Folder::new();
    let pcs = include_str!("../../../contracts/cases/processes.json");
    let pcs: Vec<Pc> = serde_json::from_str(pcs).unwrap();
    assert!(!pcs.is_empty());
    for (number, pc) in pcs.into_iter().enumerate() {
        let root = folder.0.join(number.to_string());
        fs::create_dir(&root).unwrap();
        fs::write(root.join("stat"), pc.stat.as_deref().unwrap_or(STAT)).unwrap();
        for one in &pc.processes {
            write(one, &root);
        }
        let socket = root.join("socket");
        serve(pc.windows, &socket);
        for asked in pc.asked {
            let place = json!({
                "processes": root,
                "user": USER,
                "own": OWN,
                "now": pc.now.unwrap_or(NOW),
                "ticks": 100,
                "page": 4096,
                "processors": 4,
                "socket": socket,
            });
            let mut said = call("find_processes", asked.args.clone(), place).unwrap();
            let said = match said.get("failed") {
                Some(failed) => json!({"failed": failed["text"]}),
                None => {
                    let done = said["done"].take();
                    let fields = ["pid", "program", "started", "title", "row"];
                    let shown = done["shown"].as_array().unwrap().iter();
                    let shown: Vec<_> = shown
                        .map(|one| fields.map(|name| one[name].clone()))
                        .collect();
                    json!({"text": done["text"], "note": done["note"], "shown": shown})
                }
            };
            assert_eq!(said, asked.answer, "{}: {}", pc.about, asked.args);
        }
    }
}
