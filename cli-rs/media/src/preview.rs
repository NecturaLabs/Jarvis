use crate::{
    Result, UNAVAILABLE, attachments, check,
    files::{self, MIB, Snapshot},
    process::{self, Owned},
};
use jarvis_local::layout::{self, Place};
use rustix::fs::{self as at, AtFlags, FileType, Mode, OFlags};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap};
use std::io::{ErrorKind, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{ChildStdin, ChildStdout, Command, Stdio};
use std::sync::{atomic::AtomicBool, mpsc};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

pub const CHROMIUM: &str = "/usr/lib/chromium/chromium";
const BWRAP: &str = "/usr/bin/bwrap";
const INVALID: &str = "Invalid preview action. Keep the same handle.";
const HANDLE: &str = "This preview is no longer open, or the handle is not its newest. Use the handle of the last result, or open the page again with preview_open.";
const CLOSED: &str = "No isolated browser observation. Reopen the preview.";
const LIMIT: usize = 128 * 1024;
const METRICS: &[&str] = &[
    "x",
    "y",
    "width",
    "height",
    "scrollWidth",
    "scrollHeight",
    "clippedCount",
    "brokenAnchorCount",
    "exampleLinkCount",
    "hiddenMainCount",
    "networkErrors",
];

pub struct Runtime {
    browser: PathBuf,
    worker: PathBuf,
}

impl Runtime {
    pub fn find(root: &Path) -> Option<Self> {
        process::external(Path::new(BWRAP), root)?;
        process::external(Path::new(CHROMIUM), root)?;
        let sibling = std::env::current_exe().ok()?;
        let worker = process::external(&sibling, root)?;
        let browser = process::installed("agent-browser", root)?;
        if worker != sibling || !Path::new("/etc/fonts").is_dir() {
            return None;
        }
        Some(Self { browser, worker })
    }

    /// The browser with the snapshot, and with the programs and libraries where `system` has them.
    fn command(&self, system: &Path, snapshot: &Snapshot) -> Command {
        let places = layout::places(system, &["/lib", "/lib64", "/bin"], &["/usr"]);
        let mut cmd = process::private(Path::new(BWRAP), Path::new("/"));
        cmd.args([
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--ro-bind",
            "/usr",
            "/usr",
        ])
        .args(places.iter().flat_map(Place::options))
        .args(["--ro-bind", "/etc/fonts", "/etc/fonts", "--ro-bind"])
        .arg(&self.browser)
        .args(["/agent-browser", "--ro-bind"])
        .arg(&self.worker)
        .args(["/worker", "--ro-bind"])
        .arg(snapshot.dir.path().join("build"))
        .args([
            "/build",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/profile",
            "--chdir",
            "/profile",
            "/worker",
            &snapshot.digest,
        ])
        .envs([
            ("HOME", "/profile"),
            ("TMPDIR", "/profile"),
            ("PATH", "/usr/bin"),
            ("AGENT_BROWSER_NO_VERSION_CHECK", "1"),
            ("AGENT_BROWSER_SOCKET_DIR", "/profile/socket"),
            ("PIPEWIRE_REMOTE", "/nonexistent"),
            ("PULSE_SERVER", "unix:/nonexistent"),
        ]);
        cmd
    }
}

fn request(name: &str, args: &Value) -> Result<Value> {
    if let Some(screenshot) = args.get("screenshot")
        && !screenshot.is_boolean()
    {
        return Err(INVALID);
    }
    if name == "preview_inspect" {
        if let Some(metric) = args.get("metric")
            && !metric.as_str().is_some_and(|m| METRICS.contains(&m))
        {
            return Err(INVALID);
        }
        if (args.get("expected").is_some() || args.get("requirement").is_some())
            && (args.get("metric").is_none()
                || !args["expected"]
                    .as_i64()
                    .is_some_and(|v| (-1_000_000..=1_000_000).contains(&v))
                || !args["requirement"]
                    .as_str()
                    .is_some_and(|s| (1..=100).contains(&s.chars().count())))
        {
            return Err(
                "To test a value, supply requirement, metric and expected. Keep the same handle.",
            );
        }
        return Ok(json!([]));
    }
    let action = args["action"].as_str().ok_or(INVALID)?;
    let reference = || {
        let value = args["ref"]
            .as_str()
            .ok_or("Provide ref for this action. Keep the same handle.")?;
        let value = value.strip_prefix('@').unwrap_or(value);
        let digits = value.strip_prefix('e').ok_or(INVALID)?;
        if !(1..=6).contains(&digits.len()) || !digits.bytes().all(|b| b.is_ascii_digit()) {
            return Err(INVALID);
        }
        Ok(format!("@{value}"))
    };
    match action {
        "reload" => Ok(json!(["reload"])),
        "focus" | "click" => Ok(json!([action, reference()?])),
        "type" => {
            let target = reference()?;
            let text = args["text"]
                .as_str()
                .ok_or("Provide text for type. Keep the same handle.")?;
            if text.chars().count() > 512 {
                return Err(INVALID);
            }
            Ok(json!(["fill", target, text]))
        }
        "key" => {
            let key = args["key"]
                .as_str()
                .ok_or("Provide key for key. Keep the same handle.")?;
            if !matches!(
                key,
                "Tab"
                    | "Shift+Tab"
                    | "Enter"
                    | "Escape"
                    | "PageDown"
                    | "PageUp"
                    | "Space"
                    | "End"
                    | "Home"
                    | "ArrowLeft"
                    | "ArrowRight"
                    | "ArrowUp"
                    | "ArrowDown"
            ) && !matches!(key.as_bytes(), [k] if k.is_ascii_alphanumeric())
            {
                return Err(INVALID);
            }
            Ok(json!(["press", key]))
        }
        "wheel" => {
            let dy = args["dy"]
                .as_i64()
                .ok_or("Provide dy for wheel. Keep the same handle.")?;
            let dx = args
                .get("dx")
                .map_or(Some(0), Value::as_i64)
                .ok_or(INVALID)?;
            Ok(json!([
                "mouse",
                "wheel",
                dy.clamp(-2000, 2000).to_string(),
                dx.clamp(-2000, 2000).to_string()
            ]))
        }
        "viewport" => {
            let w = args["width"]
                .as_u64()
                .ok_or("Provide width for viewport. Keep the same handle.")?;
            let h = args
                .get("height")
                .map_or(Some(800), Value::as_u64)
                .ok_or(INVALID)?;
            if !(240..=3000).contains(&w) || !(240..=3000).contains(&h) {
                return Err(INVALID);
            }
            Ok(json!(["set", "viewport", w.to_string(), h.to_string()]))
        }
        _ => Err(INVALID),
    }
}

// Bound source checks even for projects with large dependency directories. An incomplete
// scan due to the time or entry limit never establishes freshness.
fn inventory(root: &Path) -> Option<String> {
    let deadline = Instant::now() + Duration::from_millis(400);
    let mut rows = BTreeMap::new();
    let mut folders = vec![root.to_owned()];
    let mut entries = 0;
    let private = files::protected();
    while let Some(folder) = folders.pop() {
        if private.iter().any(|dir| folder.starts_with(dir)) {
            continue;
        }
        let fd = at::openat2(
            at::CWD,
            &folder,
            OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC,
            Mode::empty(),
            at::ResolveFlags::NO_SYMLINKS,
        )
        .ok()?;
        for item in at::Dir::read_from(&fd).ok()? {
            let item = item.ok()?;
            let name = item.file_name().to_str().ok()?;
            if matches!(
                name,
                "." | ".." | ".git" | "node_modules" | ".venv" | "__pycache__"
            ) {
                continue;
            }
            entries += 1;
            if entries > 10000 || Instant::now() >= deadline {
                return None;
            }
            let stat = at::statat(&fd, name, AtFlags::SYMLINK_NOFOLLOW).ok()?;
            let path = folder.join(name);
            if FileType::from_raw_mode(stat.st_mode) == FileType::Directory {
                folders.push(path);
            } else {
                rows.insert(
                    path,
                    (
                        stat.st_dev,
                        stat.st_ino,
                        stat.st_mode,
                        stat.st_size,
                        stat.st_mtime,
                        stat.st_mtime_nsec,
                        stat.st_ctime,
                        stat.st_ctime_nsec,
                    ),
                );
            }
        }
    }
    Some(files::digest(&serde_json::to_vec(&rows).ok()?))
}

struct View {
    source: Option<String>,
    output: PathBuf,
    digest: String,
    input: ChildStdin,
    output_pipe: ChildStdout,
    stop: mpsc::Sender<()>,
    timer: Option<JoinHandle<()>>,
}

impl Drop for View {
    fn drop(&mut self) {
        let _ = self.stop.send(());
        if let Some(task) = self.timer.take() {
            let _ = task.join();
        }
    }
}

impl View {
    fn start(
        snapshot: Snapshot,
        source: Option<String>,
        mut command: Command,
        lifetime: Duration,
    ) -> Result<Self> {
        let (stop, wait) = mpsc::channel();
        let (ready, ports) = mpsc::sync_channel(1);
        let output = snapshot.output.clone();
        let digest = snapshot.digest.clone();
        // The launching thread must outlive the browser for --die-with-parent.
        let timer = thread::Builder::new()
            .name("jarvis-preview-expiry".into())
            .spawn(move || {
                let _snapshot = snapshot;
                let Ok(child) = command.stdin(Stdio::piped()).stdout(Stdio::piped()).spawn() else {
                    return;
                };
                let mut child = Owned(child);
                if let (Some(input), Some(output)) = (child.0.stdin.take(), child.0.stdout.take())
                    && ready.send((input, output)).is_ok()
                {
                    let _ = wait.recv_timeout(lifetime);
                }
            })
            .map_err(|_| CLOSED)?;
        let (input, output_pipe) = ports.recv().map_err(|_| CLOSED)?;
        let view = Self {
            source,
            output,
            digest,
            input,
            output_pipe,
            stop,
            timer: Some(timer),
        };
        at::fcntl_setfl(&view.output_pipe, OFlags::NONBLOCK).map_err(|_| CLOSED)?;
        at::fcntl_setfl(&view.input, OFlags::NONBLOCK).map_err(|_| CLOSED)?;
        Ok(view)
    }

    fn observe(
        &mut self,
        mut command: Value,
        capture: bool,
        cancel: &AtomicBool,
    ) -> Result<(Value, Option<String>)> {
        if capture {
            command
                .as_array_mut()
                .ok_or(INVALID)?
                .insert(0, json!("capture"));
        }
        check(cancel)?;
        self.input
            .write_all(format!("{command}\n").as_bytes())
            .map_err(|_| CLOSED)?;
        let deadline = Instant::now() + Duration::from_secs(20);
        let limit = LIMIT + if capture { 4 * MIB + 1 } else { 0 };
        let mut data = Vec::new();
        let mut chunk = [0; 8192];
        while Instant::now() < deadline {
            check(cancel)?;
            match self.output_pipe.read(&mut chunk) {
                Ok(0) => break,
                Ok(n) => data.extend_from_slice(&chunk[..n]),
                Err(e) if e.kind() == ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_millis(20));
                    continue;
                }
                Err(_) => break,
            }
            if data.len() > limit {
                break;
            }
            if let Some(line) = data.strip_suffix(b"\n") {
                let (frame, body) = if capture {
                    let i = line.iter().position(|b| *b == b'\t').ok_or(CLOSED)?;
                    (&line[..i], &line[i + 1..])
                } else {
                    (&[][..], line)
                };
                if body.len() > LIMIT || body.contains(&b'\n') {
                    return Err(CLOSED);
                }
                let value: Value = serde_json::from_slice(body).map_err(|_| CLOSED)?;
                if !value["measurements"].is_object() {
                    return Err(CLOSED);
                }
                return Ok((value, attachments::screenshot(frame)));
            }
        }
        Err(CLOSED)
    }
}

#[derive(Default)]
pub struct Previews {
    views: HashMap<String, View>,
    builds: HashMap<PathBuf, (String, String)>,
}

impl Previews {
    pub fn clear(&mut self) {
        self.views.clear();
        self.builds.clear();
    }

    pub fn bind(&mut self, root: &Path, path: &str) -> Result<()> {
        let source = inventory(root).ok_or(CLOSED)?;
        let snapshot = Snapshot::new(root, path, false, &AtomicBool::new(false))?;
        if inventory(root).as_ref() != Some(&source) {
            return Err(CLOSED);
        }
        self.builds
            .insert(snapshot.output, (source, snapshot.digest));
        Ok(())
    }

    pub fn execute(
        &mut self,
        root: &Path,
        name: &str,
        args: &Value,
        cancel: &AtomicBool,
    ) -> Result<Value> {
        let runtime = if name == "preview_open" {
            Some(Runtime::find(root).ok_or(UNAVAILABLE)?)
        } else {
            None
        };
        self.run(root, name, args, cancel, |copy| {
            Ok(runtime.ok_or(UNAVAILABLE)?.command(Path::new("/"), copy))
        })
    }

    fn run(
        &mut self,
        root: &Path,
        name: &str,
        args: &Value,
        cancel: &AtomicBool,
        launch: impl FnOnce(&Snapshot) -> Result<Command>,
    ) -> Result<Value> {
        // No reply is outstanding between actions. EOF or unsolicited bytes mean this
        // worker cannot be reused, even if its lifetime has not elapsed.
        self.views.retain(|_, v| {
            v.timer.as_ref().is_some_and(|t| !t.is_finished())
                && matches!(v.output_pipe.read(&mut [0; 1]), Err(e) if e.kind() == ErrorKind::WouldBlock)
        });
        let handle = args["handle"].as_str().unwrap_or_default();
        if name == "preview_close" {
            self.views.remove(handle).ok_or(HANDLE)?;
            return Ok(json!({"ok":true,"text":"Closed local preview.","reason":"ok"}));
        }
        let (mut view, command) = if name == "preview_open" {
            let lifetime = args
                .get("lifetime")
                .map_or(Some(180), Value::as_u64)
                .filter(|n| (30..=900).contains(n))
                .ok_or("Use a lifetime from 30 to 900 seconds.")?;
            let source = inventory(root);
            let copy = Snapshot::new(root, args["path"].as_str().ok_or(INVALID)?, false, cancel)?;
            let cmd = launch(&copy)?;
            if self.views.len() >= 2 {
                let old = self
                    .views
                    .iter()
                    .find(|(_, v)| {
                        v.output == copy.output && (source != v.source || copy.digest != v.digest)
                    })
                    .map(|(id, _)| id.clone())
                    .ok_or("Close an existing preview.")?;
                self.views.remove(&old);
            }
            check(cancel)?;
            (
                View::start(copy, source, cmd, Duration::from_secs(lifetime))?,
                json!(["open"]),
            )
        } else {
            let cmd = request(name, args)?;
            (self.views.remove(handle).ok_or(HANDLE)?, cmd)
        };
        let capture =
            name == "preview_open" || args["action"] == "viewport" || args["screenshot"] == true;
        let (observed, picture) = view.observe(command, capture, cancel)?;
        let stale = view.source.is_none() || view.source != inventory(root);
        check(cancel)?;
        let bound = self
            .builds
            .get(&view.output)
            .is_some_and(|(s, d)| Some(s) == view.source.as_ref() && d == &view.digest);
        let handle = format!("{:016x}", getrandom::u64().map_err(|_| CLOSED)?);
        let mut note = format!("Local handle {handle}. Build {}.", view.digest);
        let metrics = &observed["measurements"];
        if [
            "brokenAnchorCount",
            "exampleLinkCount",
            "downloadMismatchCount",
        ]
        .iter()
        .any(|m| metrics[*m].as_u64().unwrap_or(0) > 0)
        {
            note.push_str(" Check links and download labels. Keep mock profiles as plain text. Remove unavailable downloads or offer a working print action.");
        }
        if stale {
            note.push_str(" This is the page as it was before the files changed. Build if the project needs it, then call preview_open again.");
        } else if capture && picture.is_none() {
            note.push_str(" Screenshot unavailable. Use measurements only.");
        }
        // Said when the page opens. Repeating it with every key press only takes room.
        if !bound && !stale && name != "preview_interact" {
            note.push_str(" Build unverified. Use observations only for plain HTML. For compiled sites run a direct build check and reopen its output.");
        }
        let reason = if name == "preview_inspect" && args.get("expected").is_some() {
            let metric = args["metric"].as_str().ok_or(INVALID)?;
            let status = match metrics[metric].as_i64() {
                Some(n) if bound && !stale => {
                    if Some(n) == args["expected"].as_i64() {
                        "verified"
                    } else {
                        "failed"
                    }
                }
                _ => "blocked",
            };
            note.push_str(&format!(" {metric}: {status}."));
            status
        } else if stale {
            "stale"
        } else {
            "ok"
        };
        let mut result = json!({"ok":matches!(reason,"ok"|"verified"),"reason":reason,
            "source":"file","text":format!("{note}\n{observed}"),"handle":handle,"build":view.digest});
        if !stale && let Some(image) = picture {
            result["images"] = json!([image]);
        }
        self.views.insert(handle, view);
        Ok(result)
    }
}

#[cfg(test)]
mod tests;
