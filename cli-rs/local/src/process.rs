//! Commands are ordinary local processes. Only direct checks use argument vectors.
use crate::Local;
#[cfg(target_os = "linux")]
use crate::confined;
use jarvis_contracts::TEXTS;
use serde_json::{Value, json};
use std::io::{self, Read};
#[cfg(unix)]
use std::os::unix::{
    io::AsFd,
    process::{CommandExt, ExitStatusExt},
};
#[cfg(windows)]
use std::os::windows::{io::AsRawHandle, process::CommandExt};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

const STREAM: usize = 16000;
const OUTPUT: usize = 32000;
/// How long to keep collecting output once the command is over but something it started is not.
#[cfg(unix)]
const LINGER: Duration = Duration::from_millis(300);

pub enum Stage {
    Direct(Vec<String>),
    Shell(String),
}

impl Stage {
    fn command(&self) -> io::Result<Command> {
        match self {
            Self::Direct(args) => {
                let mut cmd = Command::new(&args[0]);
                cmd.args(&args[1..]);
                Ok(cmd)
            }
            Self::Shell(script) => {
                #[cfg(unix)]
                let mut cmd = Command::new("/bin/sh");
                #[cfg(unix)]
                cmd.arg("-c").arg(script);
                #[cfg(windows)]
                let mut cmd = Command::new(system_tool("cmd.exe")?);
                #[cfg(windows)]
                cmd.raw_arg(format!("/d /s /c \"{script}\""));
                Ok(cmd)
            }
        }
    }
}

#[cfg(windows)]
fn system_tool(name: &str) -> io::Result<std::path::PathBuf> {
    std::env::var_os("SystemRoot")
        .map(std::path::PathBuf::from)
        .filter(|p| p.is_absolute())
        .map(|p| p.join("System32").join(name))
        .ok_or_else(|| io::ErrorKind::NotFound.into())
}

#[cfg(unix)]
fn stop(child: &mut Child) {
    use rustix::process::{Pid, Signal, kill_process_group};
    let _ = kill_process_group(Pid::from_child(child), Signal::KILL);
}

#[cfg(windows)]
fn stop(child: &mut Child) {
    if child.try_wait().is_ok_and(|status| status.is_none())
        && let Ok(path) = system_tool("taskkill.exe")
        && let Ok(mut task) = Command::new(path)
            .args(["/PID", &child.id().to_string(), "/T", "/F"])
            .creation_flags(0x08000000)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
    {
        let start = Instant::now();
        while task.try_wait().is_ok_and(|s| s.is_none()) {
            if start.elapsed() >= Duration::from_secs(3) {
                let _ = task.kill();
                let _ = task.wait();
                break;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    }
}

struct Pipe<R> {
    reader: R,
    bytes: Vec<u8>,
    tail: Vec<u8>,
    eof: bool,
}

impl<R: Read> Pipe<R> {
    #[cfg(unix)]
    fn new(reader: R) -> io::Result<Self>
    where
        R: AsFd,
    {
        use rustix::fs::{OFlags, fcntl_getfl, fcntl_setfl};
        fcntl_setfl(&reader, fcntl_getfl(&reader)? | OFlags::NONBLOCK)?;
        Ok(Self {
            reader,
            bytes: Vec::new(),
            tail: Vec::new(),
            eof: false,
        })
    }

    #[cfg(windows)]
    fn new(reader: R) -> io::Result<Self> {
        Ok(Self {
            reader,
            bytes: Vec::new(),
            tail: Vec::new(),
            eof: false,
        })
    }

    fn drain(&mut self) -> io::Result<bool>
    where
        R: PipeHandle,
    {
        if self.eof {
            return Ok(false);
        }
        let mut buf = [0u8; 8192];
        #[cfg(windows)]
        {
            use windows_sys::Win32::{Foundation::ERROR_BROKEN_PIPE, System::Pipes::PeekNamedPipe};
            let mut available = 0;
            // SAFETY: this pipe is owned by self, and available is a writable DWORD.
            if unsafe {
                PeekNamedPipe(
                    self.reader.as_raw_handle(),
                    std::ptr::null_mut(),
                    0,
                    std::ptr::null_mut(),
                    &mut available,
                    std::ptr::null_mut(),
                )
            } == 0
            {
                let error = io::Error::last_os_error();
                if error.raw_os_error() == Some(ERROR_BROKEN_PIPE as i32) {
                    self.eof = true;
                    return Ok(false);
                }
                return Err(error);
            }
            if available == 0 {
                return Ok(false);
            }
        }
        match self.reader.read(&mut buf) {
            Ok(0) => {
                self.eof = true;
                Ok(false)
            }
            Ok(n) => {
                const TAIL: usize = 4096;
                let keep = n.min(TAIL);
                self.tail
                    .drain(..(self.tail.len() + keep).saturating_sub(TAIL));
                self.tail.extend_from_slice(&buf[n - keep..n]);
                self.bytes
                    .extend_from_slice(&buf[..n.min(STREAM + 1 - self.bytes.len())]);
                Ok(true)
            }
            Err(e)
                if matches!(
                    e.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                ) =>
            {
                Ok(false)
            }
            Err(e) => Err(e),
        }
    }
}

#[cfg(unix)]
use AsFd as PipeHandle;
#[cfg(windows)]
use AsRawHandle as PipeHandle;

/// Processes a finished command left running, such as a development server.
#[cfg(unix)]
pub(crate) struct Background {
    group: rustix::process::Pid,
    gone: std::sync::Arc<AtomicBool>,
}

#[cfg(unix)]
impl Background {
    /// Keep reading what they print, so a full or closed pipe never stops them.
    fn watch(
        group: rustix::process::Pid,
        mut out: Pipe<std::process::ChildStdout>,
        mut err: Pipe<std::process::ChildStderr>,
    ) -> Self {
        let gone = std::sync::Arc::new(AtomicBool::new(false));
        let ended = gone.clone();
        std::thread::spawn(move || {
            loop {
                // The group's number cannot be reused while a member is alive.
                if !ended.load(Ordering::Acquire) && !alive(group) {
                    ended.store(true, Ordering::Release);
                }
                while out.drain().is_ok_and(|more| more) | err.drain().is_ok_and(|more| more) {}
                if ended.load(Ordering::Acquire) && out.eof && err.eof {
                    return;
                }
                std::thread::sleep(Duration::from_millis(200));
            }
        });
        Self { group, gone }
    }
}

#[cfg(unix)]
impl Drop for Background {
    fn drop(&mut self) {
        if !self.gone.load(Ordering::Acquire) {
            let _ = rustix::process::kill_process_group(self.group, rustix::process::Signal::KILL);
        }
    }
}

#[cfg(unix)]
fn alive(group: rustix::process::Pid) -> bool {
    rustix::process::test_kill_process_group(group).is_ok()
}

/// The shell's exit status without reaping it, so its process group keeps its number.
#[cfg(unix)]
fn ended(child: &Child) -> bool {
    use rustix::process::{Pid, WaitId, WaitIdOptions, waitid};
    let options = WaitIdOptions::EXITED | WaitIdOptions::NOHANG | WaitIdOptions::NOWAIT;
    matches!(
        waitid(WaitId::Pid(Pid::from_child(child)), options),
        Ok(Some(_))
    )
}

struct Exit {
    test_tail: String,
    code: Option<i32>,
    text: String,
    reason: &'static str,
    started: bool,
    uncertain: bool,
    truncated: bool,
    /// What the program on the other side says about it, never output of the command.
    note: Option<String>,
}

impl Exit {
    fn stopped(reason: &'static str, started: bool) -> Self {
        let text = match reason {
            "timeout" => const { TEXTS.at("receipt").at("timed_out").words() },
            "cancelled" => "Command cancelled.",
            "launch_failed" => "Executable or working directory not found.",
            _ => "Could not collect command output.",
        };
        Self {
            code: None,
            test_tail: String::new(),
            text: if started {
                format!("{text} Inspect possible changes before proceeding.")
            } else {
                text.into()
            },
            reason,
            started,
            uncertain: started,
            truncated: false,
            note: None,
        }
    }

    fn done(status: ExitStatus, stdout: &[u8], stderr: &[u8]) -> Self {
        #[cfg(unix)]
        let code = status
            .code()
            .unwrap_or_else(|| -status.signal().unwrap_or(1));
        #[cfg(windows)]
        let code = status.code().unwrap_or(1);
        let mut text = format!("exit {code}");
        for stream in [stdout, stderr] {
            if !stream.is_empty() {
                text.push('\n');
                text.push_str(&String::from_utf8_lossy(
                    &stream[..stream.len().min(STREAM)],
                ));
            }
        }
        Self {
            code: Some(code),
            test_tail: String::new(),
            text: text.trim_end().to_owned(),
            reason: if status.success() { "ok" } else { "failed" },
            started: true,
            uncertain: false,
            truncated: stdout.len() > STREAM || stderr.len() > STREAM,
            note: None,
        }
    }
}

impl Local {
    fn collect(
        active: impl Fn() -> bool,
        child: &mut Child,
        deadline: Instant,
        cancel: &AtomicBool,
        #[cfg(unix)] mut background: Option<&mut Vec<Background>>,
    ) -> io::Result<Exit> {
        #[cfg(unix)]
        let mut over: Option<Instant> = None;
        let mut out = Pipe::new(child.stdout.take().unwrap())?;
        let mut err = Pipe::new(child.stderr.take().unwrap())?;
        let mut next_trust = Instant::now();
        loop {
            if cancel.load(Ordering::Relaxed) {
                return Ok(Exit::stopped("cancelled", true));
            }
            let now = Instant::now();
            if now >= deadline {
                return Ok(Exit::stopped("timeout", true));
            }
            if now >= next_trust {
                if !active() {
                    return Ok(Exit::stopped("cancelled", true));
                }
                next_trust = now + Duration::from_millis(50);
            }
            let progress = out.drain()? | err.drain()?;
            let closed = out.eof && err.eof;
            // A server started with & keeps the pipes open after the command itself is over.
            #[cfg(unix)]
            let closed = closed
                || background.is_some()
                    && ended(child)
                    && over.get_or_insert(now).elapsed() >= LINGER;
            // Do not reap the group leader while its process group is still needed.
            if closed && let Some(status) = child.try_wait()? {
                let mut result = Exit::done(status, &out.bytes, &err.bytes);
                result.test_tail = format!(
                    "{}\n{}",
                    String::from_utf8_lossy(&out.tail),
                    String::from_utf8_lossy(&err.tail)
                );
                #[cfg(unix)]
                if let Some(running) = background.take() {
                    let group = rustix::process::Pid::from_child(child);
                    if alive(group) {
                        result.text.push_str(&format!(
                            "\nStill running in the background. It stops when this chat closes. To stop it now: kill -- -{}",
                            group.as_raw_nonzero()
                        ));
                        running.push(Background::watch(group, out, err));
                    }
                }
                return Ok(result);
            }
            if !progress {
                std::thread::sleep(Duration::from_millis(5));
            }
        }
    }

    fn run_one(&mut self, stage: &Stage, deadline: Instant, cancel: &AtomicBool) -> Exit {
        if !self.allowed() || cancel.load(Ordering::Relaxed) {
            return Exit::stopped("cancelled", false);
        }
        if Instant::now() >= deadline {
            return Exit::stopped("timeout", false);
        }
        #[cfg(target_os = "linux")]
        let mut confined = None;
        #[cfg(target_os = "linux")]
        if let Some(rules) = &self.confinement {
            match rules.command(stage, deadline.duration_since(Instant::now()), &self.reach) {
                Ok(ready) => confined = Some(ready),
                Err(_) => {
                    let mut exit = Exit::stopped("launch_failed", false);
                    exit.text = "The sandbox for this command did not start.".into();
                    if let Some(folder) = &self.reach.folder {
                        let folder = folder.display();
                        exit.text = format!("{} Create {folder} first.", exit.text);
                    }
                    return exit;
                }
            }
        }
        #[cfg(target_os = "linux")]
        let result = match &mut confined {
            Some(ready) => self.launch(&mut ready.command, deadline, cancel),
            None => self.launch_here(stage, deadline, cancel),
        };
        #[cfg(not(target_os = "linux"))]
        let result = self.launch_here(stage, deadline, cancel);
        #[cfg(target_os = "linux")]
        let result = Exit {
            note: self.reach.said(confined.and_then(confined::Confined::end)),
            ..result
        };
        result
    }

    fn launch_here(&mut self, stage: &Stage, deadline: Instant, cancel: &AtomicBool) -> Exit {
        match stage.command() {
            Ok(mut cmd) => self.launch(&mut cmd, deadline, cancel),
            Err(_) => Exit::stopped("launch_failed", false),
        }
    }

    fn launch(&mut self, cmd: &mut Command, deadline: Instant, cancel: &AtomicBool) -> Exit {
        cmd.current_dir(&self.root)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        if let Some(dir) = self.scratch_dir() {
            cmd.env("TMPDIR", dir);
            #[cfg(windows)]
            {
                cmd.env("TEMP", dir);
                cmd.env("TMP", dir);
            }
        }
        if self.editor {
            for (k, _) in std::env::vars_os() {
                let key = k.to_string_lossy().to_ascii_uppercase();
                if key.starts_with("T3_ACP_MCP_") || key == "T3CODE_THREAD_ID" {
                    cmd.env_remove(k);
                }
            }
        }
        #[cfg(unix)]
        cmd.process_group(0);
        #[cfg(windows)]
        cmd.creation_flags(0x08000000);
        let Ok(mut child) = cmd.spawn() else {
            return Exit::stopped("launch_failed", false);
        };
        #[cfg(unix)]
        let mut background = vec![];
        let result = Self::collect(
            || self.allowed(),
            &mut child,
            deadline,
            cancel,
            #[cfg(unix)]
            Some(&mut background),
        )
        .unwrap_or_else(|_| Exit::stopped("output_failed", true));
        #[cfg(unix)]
        self.background.append(&mut background);
        if result.uncertain {
            stop(&mut child);
            let _ = child.kill();
            let _ = child.wait();
        }
        result
    }

    pub(crate) fn run_stages(&mut self, stages: &[Stage], cancel: &AtomicBool) -> Value {
        let start = Instant::now();
        let deadline = start + self.timeout;
        let mut output = String::new();
        let mut truncated = false;
        let mut codes = vec![];
        let mut notes: Vec<String> = vec![];
        for (idx, stage) in stages.iter().enumerate() {
            let result = self.run_one(stage, deadline, cancel);
            let ok = result.code == Some(0);
            let started = idx > 0 || result.started;
            let text = if stages.len() == 1 {
                result.text
            } else {
                format!("Check {}/{} · {}", idx + 1, stages.len(), result.text)
            };
            if let Some(code) = result.code {
                codes.push(code);
            }
            notes.extend(result.note.filter(|note| !notes.contains(note)));
            let too_long = output.len() + text.len() + 1 > OUTPUT;
            truncated |= result.truncated || too_long;
            let last = idx + 1 == stages.len();
            if !ok || last && too_long {
                output.insert_str(0, &format!("{text}\n"));
            } else if output.len() < OUTPUT {
                output.push_str(&text);
                output.push('\n');
            }
            output.truncate(output.floor_char_boundary(OUTPUT));
            if !ok || last {
                let note = (!notes.is_empty()).then(|| notes.join("\n"));
                return json!({"ok":ok,"note":note,"test_tail":result.test_tail,"text":output.trim_end(),"exit_code":result.code,"exit_codes":codes,
                    "elapsed":start.elapsed().as_secs_f64(),"reason":result.reason,"origin":"shell",
                    "dispatched":started,"acted":started,"truncated":truncated,"uncertain":result.uncertain,
                    "category":if result.uncertain{"uncertain"}else if result.reason=="launch_failed"{"failed"}else{result.reason}});
            }
        }
        unreachable!("a validated command has a stage")
    }
}

#[cfg(target_os = "linux")]
pub(crate) fn isolated_exit(
    child: &mut Child,
    deadline: Instant,
    cancel: &AtomicBool,
    active: impl Fn() -> bool,
) -> io::Result<Value> {
    let exit = Local::collect(active, child, deadline, cancel, None)?;
    if exit.uncertain {
        let _ = child.kill();
        let _ = child.wait();
    }
    Ok(
        json!({"exit_code":exit.code,"ok":exit.code==Some(0),"dispatched":true,"origin":"shell","reason":exit.reason,
        "category":exit.reason,"text":exit.text,"truncated":exit.truncated,"test_tail":exit.test_tail,
        "note":"Isolated snapshot. Direct process exit only. Verify the tested behavior separately."}),
    )
}
