//! `pc_stats` and the looks of a watch when a part of the PC hangs or fails, on made-up PCs in a folder.
//! Python's own tests run with the program too (`tests/rust_watch_plugin.py`): they hold the words and what a
//! look finds.
//!
//! A file that hangs is a pipe that nobody writes to: whoever reads it waits, as for a driver that does not
//! come back.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    fs,
    io::{Read as _, Write as _},
    os::unix::{
        fs::{PermissionsExt as _, symlink},
        net::UnixListener,
    },
    path::{Path, PathBuf},
    process::Command,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    thread,
    time::{Duration, Instant},
};

use jarvis_system::scope::Stop;
use jarvis_tools_processes::{Pc, Space, call};
use serde_json::{Value, json};

const USER: u32 = 1000;
const GIB: u64 = 1 << 30;
/// Longer than one part is waited for, and shorter than Python waits for the program.
const SOON: Duration = Duration::from_secs(8);

/// What hangs is known to the whole program, so these tests run one after another.
static ALONE: Mutex<()> = Mutex::new(());

fn alone() -> MutexGuard<'static, ()> {
    ALONE.lock().unwrap_or_else(PoisonError::into_inner)
}

struct Folder(PathBuf);

impl Folder {
    fn new(name: &str) -> Self {
        let name = format!("jarvis-looks-{}-{name}", std::process::id());
        let path = std::env::temp_dir().join(name);
        fs::create_dir(&path).unwrap();
        Self(path)
    }

    fn write(&self, file: &str, text: &str) -> PathBuf {
        let path = self.0.join(file);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, text).unwrap();
        path
    }

    /// Puts a pipe there that nobody writes to.
    fn hang(&self, file: &str) -> Hanging {
        let path = self.0.join(file);
        let _ = fs::remove_file(&path);
        let made = Command::new("mkfifo").arg(&path).status().unwrap();
        assert!(made.success());
        Hanging(path)
    }

    fn process(&self, pid: u32, state: &str, used: u64) {
        let _ = fs::remove_file(self.0.join(format!("{pid}/stat")));
        let stat =
            format!("{pid} (orbit) {state} 1 0 0 0 0 0 0 0 0 0 {used} 0 0 0 0 0 0 0 500 0\n");
        self.write(&format!("{pid}/stat"), &stat);
        self.write(
            &format!("{pid}/status"),
            "Uid:\t1000 1000 1000 1000\nThreads:\t1\n",
        );
        self.write(&format!("{pid}/cmdline"), "/usr/bin/orbit\0");
        self.write(&format!("{pid}/statm"), "10 5 0\n");
        let _ = symlink("/usr/bin/orbit", self.0.join(format!("{pid}/exe")));
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// A file whose readers hang until this is dropped.
struct Hanging(PathBuf);

impl Hanging {
    /// Lets everybody go who reads it now, with nothing read.
    fn come_back(&self) {
        let writer = fs::OpenOptions::new().read(true).write(true).open(&self.0);
        let other = self.0.with_extension("gone");
        fs::rename(&self.0, other).unwrap();
        thread::sleep(Duration::from_millis(50));
        drop(writer);
    }
}

/// A PC whose disks are this large, but for the folder `/hangs`.
struct Test;

impl Pc for Test {
    fn pause(&self, _: Duration) {}

    fn space(&self, folder: &Path) -> Option<Space> {
        if folder == Path::new("/hangs") {
            thread::sleep(SOON * 2);
        }
        Some(Space {
            total: 100 * GIB,
            used: 40 * GIB,
        })
    }
}

fn asked(name: &str, args: Value, setting: &Value) -> Value {
    let pc: Arc<dyn Pc> = Arc::new(Test);
    let done = call(name, args, setting.clone(), &pc, &Stop::default()).unwrap();
    done["done"].clone()
}

/// The PC in a folder, and how the program finds it.
fn pc(folder: &Folder) -> Value {
    folder.write("stat", "cpu  100 0 0 900 0 0 0 0\nbtime 1000\n");
    folder.write(
        "meminfo",
        "MemTotal: 67108864 kB\nMemAvailable: 50331648 kB\n",
    );
    folder.write("cpuinfo", "model name\t: Test CPU 9000\n");
    folder.write("uptime", "183600.5 9000.0\n");
    folder.write("sys/class/hwmon/hwmon1/name", "k10temp\n");
    folder.write("sys/class/hwmon/hwmon1/temp1_label", "Tctl\n");
    folder.write("sys/class/hwmon/hwmon1/temp1_input", "54000\n");
    let card = "sys/class/drm/card1/device";
    folder.write(&format!("{card}/mem_info_vram_total"), "21474836480\n");
    folder.write(&format!("{card}/mem_info_vram_used"), "1073741824\n");
    folder.write(&format!("{card}/gpu_busy_percent"), "3\n");
    folder.process(4242, "S", 0);
    json!({
        "processes": folder.0, "user": USER, "own": 900, "now": 2000.0, "ticks": 100, "page": 4096,
        "processors": 4, "socket": null, "system": folder.0.join("sys"), "mounts": "/nonexistent",
        "disks": [["~", "/tmp"]], "threads": 8, "unit": "celsius",
        "environment": {"PATH": folder.0}, "largest": 1 << 20, "awake": 100.0,
    })
}

#[test]
fn a_driver_that_hangs_leaves_only_its_own_figures_out_and_is_waited_for_once() {
    let _alone = alone();
    let folder = Folder::new("card");
    let setting = pc(&folder);
    let whole = asked("pc_stats", json!({}), &setting);
    let text = whole["text"].as_str().unwrap();
    assert!(text.contains("Graphics card: 3 percent busy"), "{text}");

    let file = "sys/class/drm/card1/device/gpu_busy_percent";
    let hanging = folder.hang(file);
    let began = Instant::now();
    let first = asked("pc_stats", json!({}), &setting);
    assert!(began.elapsed() < SOON, "{:?}", began.elapsed());
    let text = first["text"].as_str().unwrap();
    assert!(!text.contains("Graphics card"), "{text}");
    for kept in [
        "Test CPU 9000",
        "54 degrees",
        "16.0 of 64.0",
        "orbit",
        "40 of 100",
        "2 days",
    ] {
        assert!(text.contains(kept), "{kept}: {text}");
    }

    let began = Instant::now();
    asked("pc_stats", json!({}), &setting);
    assert!(
        began.elapsed() < Duration::from_secs(1),
        "{:?}",
        began.elapsed()
    );

    hanging.come_back();
    folder.write(file, "7\n");
    let until = Instant::now() + SOON;
    loop {
        let text = asked("pc_stats", json!({}), &setting)["text"].to_string();
        if text.contains("7 percent busy") {
            break;
        }
        assert!(Instant::now() < until, "{text}");
        thread::sleep(Duration::from_millis(20));
    }
}

#[test]
fn a_disk_and_a_process_that_hang_leave_the_rest() {
    let _alone = alone();
    let folder = Folder::new("disk");
    let mut setting = pc(&folder);
    setting["disks"] = json!([["~", "/hangs"], ["/", "/tmp"]]);
    let hanging = folder.hang("4242/cmdline");

    let began = Instant::now();
    let said = asked("pc_stats", json!({}), &setting);
    assert!(began.elapsed() < SOON, "{:?}", began.elapsed());
    let text = said["text"].as_str().unwrap();
    assert!(text.contains("Root disk: 40 of 100"), "{text}");
    assert!(
        !text.contains("Home disk") && !text.contains("orbit"),
        "{text}"
    );
    assert!(text.contains("Graphics card"), "{text}");
    assert_eq!(said["names_programs"], false);
    hanging.come_back();
}

#[test]
fn one_file_system_is_one_disk() {
    let _alone = alone();
    let folder = Folder::new("same");
    let mut setting = pc(&folder);
    let count = |setting: &Value| {
        let text = asked("pc_stats", json!({"programs": false}), setting)["text"].to_string();
        ["Home disk", "Root disk"].map(|disk| text.contains(disk))
    };
    // Without a list of mounts: the same device, or as large and as full.
    setting["disks"] = json!([["~", "/tmp"], ["/", "/proc"]]);
    assert_eq!(count(&setting), [true, false]);
    let mounts = "1 0 0:1 / / rw - btrfs /dev/a rw\n2 1 0:2 / /srv rw - btrfs /dev/a rw\n";
    setting["mounts"] = json!(folder.write("mounts", mounts));
    setting["disks"] = json!([["~", "/srv/me"], ["/", "/"]]);
    assert_eq!(count(&setting), [true, false]);
    folder.write(
        "mounts",
        &mounts.replace("/srv rw - btrfs /dev/a", "/srv rw - ext4 /dev/b"),
    );
    assert_eq!(count(&setting), [true, true]);
}

#[test]
fn nothing_is_known_of_a_pc_that_says_nothing() {
    let _alone = alone();
    let folder = Folder::new("nothing");
    let mut setting = pc(&folder);
    for (name, value) in [
        ("processes", json!("/nonexistent")),
        ("system", json!("/nonexistent")),
    ] {
        setting[name] = value;
    }
    setting["disks"] = json!([]);
    let said = asked("pc_stats", json!({}), &setting);
    let nothing = json!({
        "text": "PC: Processor (8 threads).", "spoken": "", "written": "", "names_programs": false,
    });
    assert_eq!(said, nothing);
}

/// Answers as Hyprland does, each request after `time`.
fn hyprland(folder: &Folder, name: &str, time: Duration) -> PathBuf {
    let socket = folder.0.join(name);
    let server = UnixListener::bind(&socket).unwrap();
    thread::spawn(move || {
        for stream in server.incoming() {
            let mut stream = stream.unwrap();
            let mut asked = [0; 64];
            let size = stream.read(&mut asked).unwrap();
            let window = json!([{
                "address": "0xa1", "stableId": "a1", "class": "orbit", "title": "private words",
                "pid": 4242, "mapped": true, "workspace": {"name": "2"}, "monitor": 0,
                "at": [0, 0], "size": [10, 10],
            }]);
            let monitor = json!([{
                "id": 0, "name": "DP-1", "x": 0, "y": 0, "width": 10, "height": 10, "scale": 1.0,
                "activeWorkspace": {"name": "2"}, "specialWorkspace": {"name": ""},
            }]);
            let is_list = asked[..size].ends_with(b"clients");
            thread::sleep(time);
            let _ = write!(stream, "{}", if is_list { window } else { monitor });
        }
    });
    socket
}

fn grim(folder: &Folder, script: &str) {
    let path = folder.write("grim", &format!("#!/bin/bash\n{script}\n"));
    fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
}

/// A look at the window of `orbit`, for a freeze and for something in its picture.
fn window() -> Value {
    json!({
        "of": {"window": ["0xa1", "a1", "orbit", 4242]},
        "process": {"pid": 4242, "started": 500},
        "wait": {"trouble": null, "since": 0.0, "looks": 0},
        "freeze": {
            "frame": "", "changes": 0, "identical": 0, "elapsed": 0.0, "ticks": 0, "last": null,
            "alarmed": false, "explained": false,
        },
        "has_condition": true, "judged": true, "sees": true, "frame": "",
    })
}

#[test]
fn a_look_hands_over_a_picture_once_and_says_what_the_next_one_goes_on_from() {
    let _alone = alone();
    let folder = Folder::new("look");
    let mut setting = pc(&folder);
    setting["socket"] = json!(hyprland(&folder, "socket", Duration::ZERO));
    grim(&folder, r#"[ "$*" = "-t png -T a1 -" ] && printf picture"#);

    let first = asked("watch_look", window(), &setting);

    // `printf picture | sha256sum`, and the same in base64.
    let hash = first["frame"].as_str().unwrap();
    assert_eq!(hash.len(), 64);
    assert_eq!(first["picture"], "cGljdHVyZQ==");
    assert_eq!(first["compared"], true);
    assert_eq!(first["freeze"]["last"], json!([100.0, 0]));
    assert!(first["failed"].is_null() && first["change"].is_null());

    let mut next = window();
    next["frame"] = first["frame"].clone();
    next["freeze"] = first["freeze"].clone();
    setting["awake"] = json!(130.0);
    let second = asked("watch_look", next, &setting);
    assert_eq!(second["picture"], Value::Null);
    assert_eq!(second["freeze"]["elapsed"], 30.0);
    assert!(!second.to_string().contains("private words"));
}

#[test]
fn a_program_that_takes_the_picture_and_hangs_is_ended_in_time() {
    let _alone = alone();
    let folder = Folder::new("grim");
    let mut setting = pc(&folder);
    setting["socket"] = json!(hyprland(&folder, "socket", Duration::ZERO));
    let pid = folder.0.join("pid");
    grim(
        &folder,
        &format!("echo $$ >{}; exec sleep 60", pid.display()),
    );

    let stop = Stop::default();
    let other = stop.clone();
    let begun = pid.clone();
    let stopping = thread::spawn(move || {
        while fs::read_to_string(&begun).unwrap_or_default().is_empty() {
            thread::sleep(Duration::from_millis(10));
        }
        other.set();
    });
    setting["environment"]["PATH"] = json!(format!("{}:/usr/bin", folder.0.display()));
    let pc: Arc<dyn Pc> = Arc::new(Test);
    let began = Instant::now();
    let done = call("watch_look", window(), setting, &pc, &stop).unwrap();
    stopping.join().unwrap();

    assert!(began.elapsed() < SOON);
    assert!(done["done"]["failed"].is_string());
    let pid = fs::read_to_string(pid).unwrap();
    assert!(!Path::new("/proc").join(pid.trim()).exists());
}

#[test]
fn a_compositor_and_a_process_that_hang_are_a_failed_look_and_no_end() {
    let _alone = alone();
    let folder = Folder::new("hangs");
    let mut setting = pc(&folder);
    setting["socket"] = json!(hyprland(&folder, "slow", SOON * 2));
    grim(&folder, "printf picture");
    let began = Instant::now();
    let look = asked("watch_look", window(), &setting);
    assert!(began.elapsed() < SOON, "{:?}", began.elapsed());
    assert!(look["failed"].is_string());
    assert_eq!(look["gone"], false);

    let hanging = folder.hang("4242/stat");
    let mut waits = window();
    waits["wait"] = json!({"trouble": null, "since": 50.0, "looks": 2});
    for limit in [SOON, Duration::from_secs(1)] {
        let began = Instant::now();
        let look = asked("watch_look", waits.clone(), &setting);
        assert!(began.elapsed() < limit, "{:?}", began.elapsed());
        assert!(look["change"].is_null(), "{look}");
        assert_eq!(
            look["wait"],
            json!({"trouble": null, "since": 0.0, "looks": 0})
        );
        assert!(look["failed"].is_string());
    }
    hanging.come_back();
}

#[test]
fn what_a_watch_is_set_on_is_found_as_it_is_now() {
    let _alone = alone();
    let folder = Folder::new("target");
    let mut setting = pc(&folder);
    setting["socket"] = json!(hyprland(&folder, "socket", Duration::ZERO));
    let its = json!(["0xa1", "a1", "orbit", 4242]);
    let found = asked(
        "watch_target",
        json!({"window": its, "pid": 4242}),
        &setting,
    );
    assert_eq!(found["window"]["klass"], "orbit");
    let process = json!({"program": "orbit", "started": 500, "own": true});
    assert_eq!(found["process"], process);
    let other = json!(["0xa1", "a2", "orbit", 4242]);
    let found = asked(
        "watch_target",
        json!({"window": other, "pid": 4243}),
        &setting,
    );
    assert_eq!(found, json!({"window": null, "process": null}));
    setting["user"] = json!(0);
    let found = asked(
        "watch_target",
        json!({"window": null, "pid": 4242}),
        &setting,
    );
    assert_eq!(found["process"]["own"], false);
}
