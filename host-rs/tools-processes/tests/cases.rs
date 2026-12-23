//! What is listed of a PC's processes and which may be stopped, from the cases Python is held to as well
//! (`contracts/cases/processes.json`, `stops.json` and `stops_opened.json`, `tests/test_process_cases.py` and
//! `tests/test_pc_processes.py`). Stopping is tried on processes that these tests started, and on no others.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    fs,
    io::{Read as _, Write as _},
    os::unix::{fs::symlink, net::UnixListener, process::ExitStatusExt as _},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::Arc,
    thread,
    time::{Duration, Instant},
};

use jarvis_system::scope::Stop;
use jarvis_tools_processes::Computer;
use serde::Deserialize;
use serde_json::{Value, json};

const USER: u32 = 1000;
const OWN: u32 = 900; // Jarvis's own process
const NOW: f64 = 1_010_000.0;
const STAT: &str = "cpu 1 2 3\nbtime 1000000\n";
const UNIT: &str = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/x.scope";

fn call(name: &str, args: Value, setting: Value) -> Option<Value> {
    let pc: Arc<dyn jarvis_tools_processes::Pc> = Arc::new(Computer);
    jarvis_tools_processes::call(name, args, setting, &pc, &Stop::default())
}

/// `tests/process_trees.py` reads the same form.
#[derive(Deserialize)]
struct Pc<A> {
    about: String,
    processes: Vec<Process>,
    windows: Option<Vec<Value>>,
    asked: Vec<A>,
    /// The windows that requests heard in PC audio opened. Without them, the user asks.
    opened: Option<Value>,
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
    #[serde(default)]
    session: u32,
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

impl<A> Pc<A> {
    /// Writes it into a new folder, and says how the program finds it.
    fn write(&self, root: &Path) -> Value {
        fs::create_dir(root).unwrap();
        fs::write(root.join("stat"), self.stat.as_deref().unwrap_or(STAT)).unwrap();
        for one in &self.processes {
            write(one, root);
        }
        let socket = root.join("socket");
        serve(self.windows.clone(), &socket, Duration::ZERO);
        json!({
            "processes": root,
            "user": USER,
            "own": OWN,
            "now": self.now.unwrap_or(NOW),
            "ticks": 100,
            "page": 4096,
            "processors": 4,
            "socket": socket,
        })
    }
}

struct Folder(PathBuf);

impl Folder {
    fn new(name: &str) -> Self {
        let name = format!("jarvis-tools-processes-{}-{name}", std::process::id());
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
        session,
        pages,
        used: [programs, kernel],
        ..
    } = one;
    let folder = folder.join(pid.to_string());
    fs::create_dir(&folder).unwrap();
    let state = one.state.as_deref().unwrap_or("S");
    let start = one.start.unwrap_or(500_000);
    let stat = format!(
        "{pid} ({command}) {state} {parent} 0 {session} 0 0 {flags} 0 0 0 0 {programs} {kernel} \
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

/// Answers for `windows` as Hyprland does after that time, or closes without an answer.
fn serve(windows: Option<Vec<Value>>, socket: &Path, after: Duration) {
    let server = UnixListener::bind(socket).unwrap();
    thread::spawn(move || {
        while let Ok((mut stream, _)) = server.accept() {
            let mut asked = [0; 9];
            stream.read_exact(&mut asked).unwrap();
            assert_eq!(&asked, b"j/clients");
            thread::sleep(after);
            if let Some(windows) = &windows {
                let answer = serde_json::to_vec(windows).unwrap();
                stream.write_all(&answer).unwrap();
            }
        }
    });
}

#[test]
fn processes_are_listed_as_the_shared_cases_say() {
    let folder = Folder::new("lists");
    let pcs = include_str!("../../../contracts/cases/processes.json");
    let pcs: Vec<Pc<Asked>> = serde_json::from_str(pcs).unwrap();
    assert!(!pcs.is_empty());
    for (number, pc) in pcs.into_iter().enumerate() {
        let place = pc.write(&folder.0.join(number.to_string()));
        for asked in pc.asked {
            let mut said = call("find_processes", asked.args.clone(), place.clone()).unwrap();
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

#[test]
fn processes_are_stopped_as_the_shared_cases_say() {
    type Asked = ((u32, String, u64), Option<Value>);
    let folder = Folder::new("checks");
    let pcs = [
        include_str!("../../../contracts/cases/stops.json"),
        include_str!("../../../contracts/cases/stops_opened.json"),
    ];
    let pcs = pcs.map(|pcs| serde_json::from_str::<Vec<Pc<Asked>>>(pcs).unwrap());
    assert!(pcs.iter().all(|pcs| !pcs.is_empty()));
    let pcs: Vec<_> = pcs.into_iter().flatten().collect();
    for (number, pc) in pcs.into_iter().enumerate() {
        let place = pc.write(&folder.0.join(number.to_string()));
        for ((pid, program, started), why) in pc.asked {
            let listed = json!({
                "pid": pid,
                "program": program,
                "started": started,
                "foreign": pc.opened.is_some(),
                "opened": pc.opened.clone().unwrap_or_else(|| json!([])),
            });
            let said = call("check_process", listed.clone(), place.clone()).unwrap();
            let said = said.get("failed").map(|failed| {
                let fields = ["kind", "text", "note", "origin"];
                json!(fields.map(|name| failed[name].clone()))
            });
            assert_eq!(said, why, "{}: {listed}", pc.about);
        }
    }
}

/// A process of this test's, and a PC on which it runs as `orbit`. Dropping it ends it.
struct Orbit {
    child: Child,
    place: Value,
    folder: Folder,
}

impl Orbit {
    /// Runs a line of bash that says when it has begun.
    fn new(name: &str, line: &str) -> Self {
        let mut child = Command::new("bash")
            .args(["--noprofile", "--norc", "-c", line])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut said = [0];
        let out = child.stdout.as_mut().unwrap();
        out.read_exact(&mut said).unwrap();
        let pc = json!({"about": name, "windows": [], "asked": [], "processes": [
            {"pid": 900, "command": "jarvis", "parent": 0},
            {"pid": 901, "command": "desktop", "parent": 0},
            {"pid": child.id(), "command": "orbit", "parent": 901},
        ]});
        let pc: Pc<()> = serde_json::from_value(pc).unwrap();
        let folder = Folder::new(name);
        Self {
            place: pc.write(&folder.0.join("proc")),
            child,
            folder,
        }
    }

    /// Asks for its stop, wanted until then. Null if the question is not understood.
    fn stop(&self, change: Value, until: f64) -> Value {
        let mut asked = json!({
            "pid": self.child.id(),
            "program": "orbit",
            "started": 500_000,
            "foreign": false,
            "opened": [],
            "force": false,
            "until": until,
        });
        for (name, value) in change.as_object().unwrap() {
            asked[name] = value.clone();
        }
        call("stop_process", asked, self.place.clone()).unwrap_or_default()
    }

    fn runs(&mut self) -> bool {
        self.child.try_wait().unwrap().is_none()
    }
}

impl Drop for Orbit {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// Seconds of the clock that began with the PC.
const WANTED: f64 = 1e12;
const LATE: f64 = 1.0;

const WAITS: &str = "echo; read -r";

#[test]
fn a_process_is_told_to_end_and_waited_for() {
    let mut orbit = Orbit::new(
        "ends",
        "trap 'exit 7' TERM; echo; while :; do read -r -t 0.1; done",
    );

    assert_eq!(
        orbit.stop(json!({}), WANTED),
        json!({"done": {"ended": true}})
    );
    assert_eq!(orbit.child.wait().unwrap().code(), Some(7)); // it was asked, not killed
}

#[test]
fn a_process_that_does_not_end_is_ended_only_by_force() {
    let mut orbit = Orbit::new("stays", "trap '' TERM; echo; read -r");
    let began = Instant::now();

    assert_eq!(
        orbit.stop(json!({}), WANTED),
        json!({"done": {"ended": false}})
    );
    assert!(began.elapsed() >= Duration::from_secs(3));
    assert!(orbit.runs());
    let forced = orbit.stop(json!({"force": true}), WANTED);
    assert_eq!(forced, json!({"done": {"ended": true}}));
    assert_eq!(orbit.child.wait().unwrap().signal(), Some(9));
}

#[test]
fn another_process_with_the_number_is_told_nothing() {
    let mut orbit = Orbit::new("another", WAITS);
    for change in [
        json!({"started": 499_999}),
        json!({"program": "orbits"}),
        json!({"started": 1, "force": true}),
    ] {
        let said = orbit.stop(change, WANTED);
        assert_eq!(said["failed"]["note"], "Nothing was stopped.", "{said}");
        assert!(orbit.runs());
    }
}

#[test]
fn a_process_is_told_nothing_once_nobody_waits_for_it() {
    let mut orbit = Orbit::new("late", WAITS);
    for change in [json!({}), json!({"until": null}), json!({"force": true})] {
        let said = orbit.stop(change, LATE);
        let late = said.is_null() || said["failed"]["note"] == "Nothing was stopped.";
        assert!(late && orbit.runs(), "{said}");
    }
}

#[test]
fn a_process_is_told_nothing_when_the_look_at_it_took_too_long() {
    let mut orbit = Orbit::new("slow", WAITS);
    let socket = orbit.folder.0.join("slow-socket");
    serve(Some(vec![]), &socket, Duration::from_millis(300));
    orbit.place["socket"] = json!(socket);
    let up = fs::read_to_string("/proc/uptime").unwrap(); // the clock that `until` is of
    let now: f64 = up.split(' ').next().unwrap().parse().unwrap();

    let said = orbit.stop(json!({}), now + 0.15);

    assert_eq!(said["failed"]["note"], "Nothing was stopped.", "{said}");
    assert!(orbit.runs());
}

#[test]
fn a_process_that_has_ended_is_said_to_have() {
    let mut orbit = Orbit::new("ended", WAITS);
    orbit.child.kill().unwrap();
    orbit.child.wait().unwrap();

    let said = orbit.stop(json!({}), WANTED);

    let pid = orbit.child.id();
    let ended = format!("orbit (PID {pid}) has already ended.");
    assert_eq!(said["failed"]["text"], ended);
}
