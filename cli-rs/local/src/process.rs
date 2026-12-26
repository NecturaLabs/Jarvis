//! Commands are ordinary local processes. Only direct checks use argument vectors. What a command
//! prints goes into a file, so nothing that it leaves running can hold it up.
use crate::{
    Local,
    storage::{Dir, Identity},
    tasks::{self, HIDDEN, Moving},
};
use jarvis_contracts::TEXTS;
use regex::Regex;
use serde_json::{Value, json};
use std::fs::File;
use std::io::{self, Read, Seek, SeekFrom};
#[cfg(unix)]
use std::os::unix::process::{CommandExt, ExitStatusExt};
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{
    LazyLock,
    atomic::{AtomicBool, Ordering},
};
use std::time::{Duration, Instant};

/// The most the model gets of what one command printed. Of more it gets the start and the end.
const SHOWN: usize = 11_000;
const TEST_TAIL: u64 = 8_192;
/// The most one may print. The file would fill the drive.
const TOO_MUCH: u64 = 256 << 20;
/// How long to wait for the first words of what a command started and left running.
const LINGER: Duration = Duration::from_millis(300);
/// How long to look at a command that goes to the background: whether it fails at once, and for the
/// first line that is watched for, such as that a server listens.
const FIRST_LOOK: Duration = Duration::from_millis(250);
const FIRST_LINE: Duration = Duration::from_secs(4);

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
            #[cfg(unix)]
            Self::Shell(script) => {
                let mut cmd = Command::new("/bin/sh");
                cmd.arg("-c").arg(script);
                Ok(cmd)
            }
            #[cfg(windows)]
            Self::Shell(script) if crate::powershell::speaks(script) => {
                crate::powershell::command(script)
            }
            #[cfg(windows)]
            Self::Shell(script) => {
                let mut cmd = Command::new(system_tool("cmd.exe")?);
                cmd.raw_arg(format!("/d /s /c \"{script}\""));
                Ok(cmd)
            }
        }
    }
}

#[cfg(windows)]
pub(crate) fn system_tool(name: &str) -> io::Result<PathBuf> {
    std::env::var_os("SystemRoot")
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .map(|p| p.join("System32").join(name))
        .ok_or_else(|| io::ErrorKind::NotFound.into())
}

/// A command with all that it started.
#[cfg(unix)]
pub(crate) struct Tree(rustix::process::Pid);

#[cfg(unix)]
impl Tree {
    fn of(child: &Child) -> io::Result<Self> {
        Ok(Self(rustix::process::Pid::from_child(child)))
    }
    /// The exit code once the command itself is over, whatever it left running.
    pub(crate) fn ended(&self, child: &mut Child) -> io::Result<Option<i32>> {
        let status = child.try_wait()?;
        Ok(status.map(|status| (status.code()).unwrap_or_else(|| -status.signal().unwrap_or(1))))
    }
    /// Whether anything of it still runs. The number of a group is not given to another one while it
    /// has a member.
    pub(crate) fn alive(&self) -> bool {
        rustix::process::test_kill_process_group(self.0).is_ok()
    }
    pub(crate) fn kill(&self, child: Option<&mut Child>) {
        let _ = rustix::process::kill_process_group(self.0, rustix::process::Signal::KILL);
        if let Some(child) = child {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

/// A command with all that it started. Windows ends all of it with this handle, also when Jarvis
/// itself is ended.
#[cfg(windows)]
pub(crate) struct Tree(std::os::windows::io::OwnedHandle);

#[cfg(windows)]
impl Tree {
    fn of(child: &Child) -> io::Result<Self> {
        use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
        use windows_sys::Win32::System::JobObjects::*;
        // SAFETY: both pointers may be null. The result is checked before it is owned.
        let job = unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) };
        if job.is_null() {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: the call above made this handle, and nothing else owns it.
        let job = unsafe { OwnedHandle::from_raw_handle(job) };
        let mut rules = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        rules.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        // SAFETY: `rules` has the type and the size that this class of information has.
        let ruled = unsafe {
            SetInformationJobObject(
                job.as_raw_handle(),
                JobObjectExtendedLimitInformation,
                (&raw const rules).cast(),
                size_of_val(&rules) as u32,
            )
        };
        // SAFETY: both handles are alive.
        if ruled == 0
            || unsafe { AssignProcessToJobObject(job.as_raw_handle(), child.as_raw_handle()) } == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(Self(job))
    }
    /// The exit code once the command itself is over, whatever it left running.
    pub(crate) fn ended(&self, child: &mut Child) -> io::Result<Option<i32>> {
        Ok(child.try_wait()?.map(|status| status.code().unwrap_or(1)))
    }
    /// Whether anything of it still runs.
    pub(crate) fn alive(&self) -> bool {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::System::JobObjects::*;
        let mut told = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION::default();
        // SAFETY: `told` has the type and the size that this class of information has.
        let asked = unsafe {
            QueryInformationJobObject(
                self.0.as_raw_handle(),
                JobObjectBasicAccountingInformation,
                (&raw mut told).cast(),
                size_of_val(&told) as u32,
                std::ptr::null_mut(),
            )
        };
        asked != 0 && told.ActiveProcesses > 0
    }
    pub(crate) fn kill(&self, child: Option<&mut Child>) {
        use std::os::windows::io::AsRawHandle;
        // SAFETY: the handle is alive.
        unsafe {
            windows_sys::Win32::System::JobObjects::TerminateJobObject(self.0.as_raw_handle(), 1)
        };
        if let Some(child) = child {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

/// The file with all that a command prints.
pub(crate) struct Output {
    path: PathBuf,
    folder: Option<Identity>,
    keep: bool,
}

impl Output {
    fn new(scratch: Option<&Path>) -> io::Result<Self> {
        let folder = tasks::folder(scratch);
        // Only the private folder of the chat is made here, never through a link.
        let id = match scratch {
            Some(_) => Some(Dir::open(&folder, true)?.identity()?),
            None => None,
        };
        let name = format!("jarvis-{}.log", crate::random_id()?);
        Ok(Self {
            path: folder.join(name),
            folder: id,
            keep: false,
        })
    }
    /// Where the command writes: both of its streams, in the order in which it prints.
    fn streams(&self) -> io::Result<(Stdio, Stdio)> {
        let mut options = File::options();
        options.create_new(true);
        // The programs of Git for Windows print nothing into a file that is open only to append.
        // Both streams share one place in the file, so neither writes over the other.
        #[cfg(windows)]
        options.write(true);
        #[cfg(unix)]
        options.append(true);
        #[cfg(unix)]
        std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
        let file = options.open(&self.path)?;
        Ok((file.try_clone()?.into(), file.into()))
    }
    pub(crate) fn path(&self) -> &Path {
        &self.path
    }
    pub(crate) fn keep(&mut self, keep: bool) {
        self.keep = keep;
    }
    fn len(&self) -> u64 {
        Self::length(&self.path)
    }
    pub(crate) fn length(path: &Path) -> u64 {
        let length = Self::opened(path).and_then(|file| Ok(file.metadata()?.len()));
        length.unwrap_or(0)
    }
    /// The command can put another thing at this name: a link to what it may not read itself, or a pipe
    /// that never ends.
    fn opened(path: &Path) -> io::Result<File> {
        let (folder, name) = crate::storage::split(path)?;
        Dir::open(folder, false)?.regular(name)
    }
    pub(crate) fn too_much(&self) -> bool {
        self.len() > TOO_MUCH
    }
    /// What it holds from a place on, and where that ends.
    pub(crate) fn from(&self, at: u64, most: u64) -> (String, u64) {
        Self::read(&self.path, at, most)
    }
    pub(crate) fn read(path: &Path, at: u64, most: u64) -> (String, u64) {
        let mut bytes = vec![];
        let read = Self::opened(path).and_then(|mut file| {
            file.seek(SeekFrom::Start(at))?;
            file.take(most).read_to_end(&mut bytes)
        });
        if read.is_err() {
            return (String::new(), at);
        }
        // A letter whose end is not written yet waits for the next look.
        let whole = match std::str::from_utf8(&bytes) {
            Err(error) if error.error_len().is_none() => error.valid_up_to(),
            _ => bytes.len(),
        };
        let text = String::from_utf8_lossy(&bytes[..whole]).into_owned();
        (text.replace("\r\n", "\n"), at + whole as u64)
    }
    /// The end of it, from the start of a line where that is near.
    pub(crate) fn tail(&self, most: usize) -> String {
        let length = self.len();
        let from = length.saturating_sub(most as u64);
        let text = self.from(from, u64::MAX).0;
        let text = match text.split_once('\n') {
            Some((_, rest)) if from > 0 && !rest.trim().is_empty() => rest,
            _ => &text,
        };
        text.trim().to_owned()
    }
    /// The newest line that says anything.
    fn line(&self) -> String {
        let tail = self.tail(600);
        let line = tail
            .rsplit(['\n', '\r'])
            .find(|line| !line.trim().is_empty());
        let line = line.unwrap_or_default().trim();
        line.chars().filter(|c| !c.is_control()).take(200).collect()
    }
    /// The start and the end of a long text, and how much is left out between them.
    pub(crate) fn shorten(text: &str, most: usize, path: &Path) -> String {
        let count = text.chars().count();
        if count <= most {
            return text.to_owned();
        }
        let start = most / 4;
        let at = |n: usize| text.char_indices().nth(n).map_or(text.len(), |(at, _)| at);
        let mut first = at(start);
        first = text[..first]
            .rfind('\n')
            .filter(|&n| n > first / 2)
            .unwrap_or(first);
        let mut last = at(count - (most - start));
        last += (text[last..].find('\n').map(|n| n + 1))
            .filter(|&n| n < most / 4)
            .unwrap_or(0);
        let left = &text[first..last];
        format!(
            "{}\n[… {} of {} lines are left out here, {} characters. Narrow the command to what you need. All of it: {}]\n{}",
            &text[..first],
            left.lines().count(),
            text.lines().count(),
            left.chars().count(),
            path.display(),
            &text[last..]
        )
    }
}

impl Drop for Output {
    fn drop(&mut self) {
        let same = self.folder.is_none_or(|id| {
            (self.path.parent()).and_then(|folder| Dir::open(folder, false).ok()?.identity().ok())
                == Some(id)
        });
        if !self.keep && same {
            let _ = std::fs::remove_file(&self.path);
        }
    }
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
    /// Its ID, when it goes on in the background.
    task: Option<String>,
}

impl Exit {
    fn stopped(reason: &'static str, started: bool, printed: &str) -> Self {
        let text = match reason {
            "timeout" => const { TEXTS.at("receipt").at("timed_out").words() },
            "cancelled" => "Command cancelled.",
            "launch_failed" => "Executable or working directory not found.",
            "limit" => "Command stopped at a limit.",
            "too_much" => "Command stopped: it printed more than 256 MB.",
            _ => "Could not collect command output.",
        };
        let mut text = if started {
            format!("{text} Inspect possible changes before proceeding.")
        } else {
            text.into()
        };
        if !printed.is_empty() {
            text.push_str(&format!("\nWhat it printed until then:\n{printed}"));
        }
        Self {
            code: None,
            test_tail: String::new(),
            text,
            reason,
            started,
            uncertain: started,
            truncated: false,
            note: None,
            task: None,
        }
    }
}

/// How one command is to run.
#[derive(Clone, Copy)]
pub(crate) struct Way<'a> {
    pub script: &'a str,
    /// Not waited for at all.
    pub background: bool,
    /// What lines of a background command to tell of.
    pub watch: Option<&'a Regex>,
    /// It may hold a password.
    pub private: bool,
    pub limit: Duration,
    /// Where it serves an app that others may open, which only the sandbox of Linux lets them.
    #[cfg_attr(not(target_os = "linux"), allow(dead_code))]
    pub port: Option<u16>,
}

/// What a shell or `sqlite3` prints about a part of a script that failed, while the script as a
/// whole ends with the exit code of its last part.
fn broken(printed: &str) -> Option<&str> {
    static WORDS: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(concat!(
            r"(?m)^(?:(?:/\S*/)?(?:ba|da|z)?sh: .*(?:not found|[Ss]yntax error|unexpected|No such file|Permission denied)",
            r"|\S*: command not found",
            r"|(?:Parse|Runtime) error near line \d",
            r"|.*(?:is not recognized as (?:an internal or external command|a name of a cmdlet|the name of a cmdlet)))",
            r".*$"
        ))
        .unwrap()
    });
    WORDS.find(printed).map(|found| found.as_str().trim())
}

enum Look {
    Ended(i32),
    Stopped(&'static str),
    HandedOff,
    TimedOut,
}

/// What ends the wait for a command, beside its own end.
struct Until<'a> {
    /// A line of it.
    watch: Option<&'a Regex>,
    deadline: Instant,
    cancel: &'a AtomicBool,
    /// Whether its sandbox ended it at a limit.
    is_shut: &'a dyn Fn() -> bool,
}

impl Local {
    /// Waits for a command: until it is over, whatever it left running, prints a line that is
    /// watched for, or is no longer waited for.
    fn attend(&self, child: &mut Child, tree: &Tree, output: &Output, until: &Until<'_>) -> Look {
        let tasks = &self.tasks.0;
        let mut pause = Duration::from_millis(1);
        let mut looked = Instant::now();
        let mut line = String::new();
        loop {
            match tree.ended(child) {
                Ok(Some(code)) => {
                    let over = Instant::now();
                    while tree.alive() && over.elapsed() < LINGER {
                        std::thread::sleep(Duration::from_millis(10));
                    }
                    return Look::Ended(code);
                }
                Ok(None) => {}
                Err(_) => return Look::Stopped("output_failed"),
            }
            if until.cancel.load(Ordering::Relaxed) {
                return Look::Stopped("cancelled");
            }
            if looked.elapsed() >= Duration::from_millis(50) {
                if let Some(watch) = until.watch
                    && let Some((lines, _)) = output.from(0, u64::MAX).0.rsplit_once('\n')
                    && lines.lines().any(|line| watch.is_match(line))
                {
                    return Look::TimedOut;
                }
                if !self.allowed() {
                    return Look::Stopped("cancelled");
                }
                if output.too_much() {
                    return Look::Stopped("too_much");
                }
                if (until.is_shut)() {
                    return Look::Stopped("limit");
                }
                let newest = output.line();
                if newest != line {
                    line = newest;
                    tasks.tell(tasks::Event::Line(line.clone()));
                }
                looked = Instant::now();
            }
            if tasks.handed_off() {
                return Look::HandedOff;
            }
            if Instant::now() >= until.deadline {
                return Look::TimedOut;
            }
            std::thread::sleep(pause);
            pause = (pause * 2).min(Duration::from_millis(20));
        }
    }

    fn run_one(&mut self, stage: &Stage, way: Way, deadline: Instant, cancel: &AtomicBool) -> Exit {
        if !self.allowed() || cancel.load(Ordering::Relaxed) {
            return Exit::stopped("cancelled", false, "");
        }
        if Instant::now() >= deadline {
            return Exit::stopped("timeout", false, "");
        }
        #[cfg(target_os = "linux")]
        if let Some(rules) = &self.confinement {
            // What goes on beside the chat has its time for that.
            let left = if self.keeps {
                self.tasks.0.longest()
            } else {
                deadline.duration_since(Instant::now())
            };
            let mut confined = match rules.command(stage, left, &self.reach, way.port) {
                Ok(ready) => ready,
                Err(_) => {
                    let mut exit = Exit::stopped("launch_failed", false, "");
                    exit.text = "The sandbox for this command did not start.".into();
                    if let Some(folder) = &self.reach.folder {
                        let folder = folder.display();
                        exit.text = format!("{} Create {folder} first.", exit.text);
                    }
                    return exit;
                }
            };
            let (command, is_shut) = confined.parts();
            let result = self.launch(command, way, deadline, cancel, &is_shut);
            drop(is_shut);
            let said = if let Some(id) = &result.task {
                confined.named(id);
                self.tasks.0.holds(id, Box::new(confined));
                None
            } else {
                confined.end()
            };
            let notes = [self.reach.said(said), result.note.clone()];
            let notes: Vec<_> = notes.into_iter().flatten().collect();
            return Exit {
                note: (!notes.is_empty()).then(|| notes.join("\n")),
                ..result
            };
        }
        match stage.command() {
            Ok(mut cmd) => self.launch(&mut cmd, way, deadline, cancel, &|| false),
            Err(_) => Exit::stopped("launch_failed", false, ""),
        }
    }

    fn launch(
        &mut self,
        cmd: &mut Command,
        way: Way,
        deadline: Instant,
        cancel: &AtomicBool,
        is_shut: &dyn Fn() -> bool,
    ) -> Exit {
        let began = Instant::now();
        let failed = |_: io::Error| Exit::stopped("launch_failed", false, "");
        let output = Output::new(self.scratch_dir());
        let mut output = match output.and_then(|output| Ok((output.streams()?, output))) {
            Ok(((out, err), output)) => {
                cmd.stdout(out).stderr(err);
                output
            }
            Err(_) => {
                let mut exit = Exit::stopped("launch_failed", false, "");
                exit.text = "Not started. There is no room for what the command prints.".into();
                return exit;
            }
        };
        cmd.current_dir(&self.root).stdin(Stdio::null());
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
        let mut child = match cmd.spawn() {
            Ok(child) => child,
            Err(error) => return failed(error),
        };
        // The files belong to the command alone from here on.
        cmd.stdout(Stdio::null()).stderr(Stdio::null());
        let tree = match Tree::of(&child) {
            Ok(tree) => tree,
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return Exit::stopped("output_failed", true, "");
            }
        };
        // Asked for before this command began, it was meant for another one.
        self.tasks.0.handed_off();
        let deadline = if way.background {
            deadline.min(
                began
                    + if way.watch.is_some() {
                        FIRST_LINE
                    } else {
                        FIRST_LOOK
                    },
            )
        } else {
            deadline
        };
        let until = Until {
            watch: way.watch.filter(|_| way.background),
            deadline,
            cancel,
            is_shut,
        };
        let look = self.attend(&mut child, &tree, &output, &until);
        let stays = self.keeps;
        let printed = |output: &Output| output.from(0, u64::MAX).0;
        let shown = |output: &Output| {
            if way.private {
                return (HIDDEN.to_owned(), false);
            }
            let all = printed(output);
            let long = all.chars().count() > SHOWN;
            (Output::shorten(all.trim_end(), SHOWN, output.path()), long)
        };
        match look {
            Look::Ended(code) => {
                let (text, truncated) = shown(&output);
                let mut exit = Exit {
                    code: Some(code),
                    test_tail: output.tail(TEST_TAIL as usize),
                    text: if way.private {
                        text
                    } else {
                        format!("exit {code}\n{text}").trim_end().to_owned()
                    },
                    reason: if code == 0 { "ok" } else { "failed" },
                    started: true,
                    uncertain: false,
                    truncated,
                    note: None,
                    task: None,
                };
                if code == 0
                    && !way.private
                    && let Some(line) = broken(&printed(&output))
                {
                    let line: String = line.chars().take(200).collect();
                    exit.note = Some(format!(
                        "Exit 0 is only how the last part ended. A part before it failed: {line}"
                    ));
                }
                output.keep(truncated);
                if tree.alive() {
                    if stays {
                        let id = self.tasks.0.add(Moving {
                            command: way.script.to_owned(),
                            child: None,
                            tree,
                            output,
                            began,
                            watch: None,
                            told: 0,
                            private: way.private,
                            standing: self.standing(),
                        });
                        exit.text.push_str(&format!(
                            "\nStill running in the background as {id}. It stops when this chat closes, or with stop_command."
                        ));
                    } else {
                        tree.kill(None);
                    }
                }
                exit
            }
            Look::HandedOff | Look::TimedOut if stays => {
                // What it prints from here on is told later.
                let told = output.from(0, u64::MAX).1;
                let (text, truncated) = shown(&output);
                let id = self.tasks.0.add(Moving {
                    command: way.script.to_owned(),
                    child: Some(child),
                    tree,
                    output,
                    began,
                    watch: way.watch.cloned(),
                    told,
                    private: way.private,
                    standing: self.standing(),
                });
                let why = match look {
                    _ if way.background => format!("Started in the background as {id}."),
                    Look::TimedOut => format!(
                        "It is not over after {} s and goes on in the background as {id}.",
                        way.limit.as_secs()
                    ),
                    _ => format!("The user moved it to the background, where it goes on as {id}."),
                };
                let so_far = if text.is_empty() {
                    String::new()
                } else {
                    format!("\nWhat it printed so far:\n{text}")
                };
                Exit {
                    code: None,
                    test_tail: String::new(),
                    text: format!("{why}{so_far}"),
                    reason: "background",
                    started: true,
                    uncertain: false,
                    truncated,
                    note: Some(format!(
                        "{}{} command_output shows what it prints from here on, stop_command ends it.",
                        if way.background {
                            ""
                        } else {
                            "Do not start it a second time. "
                        },
                        if self.wakes {
                            "You are told when it ends, also after your answer: then a new turn begins by itself."
                        } else {
                            "Nothing calls you back after your answer, and it ends with it: wait for it first."
                        }
                    )),
                    task: Some(id),
                }
            }
            look => {
                tree.kill(Some(&mut child));
                let reason = match look {
                    Look::Stopped(reason) => reason,
                    _ => "timeout",
                };
                let (text, truncated) = shown(&output);
                output.keep(truncated);
                Exit {
                    truncated,
                    ..Exit::stopped(reason, true, &text)
                }
            }
        }
    }

    pub(crate) fn run_stages(&mut self, stages: &[Stage], way: Way, cancel: &AtomicBool) -> Value {
        const OUTPUT: usize = 32_000;
        let start = Instant::now();
        let deadline = start + way.limit;
        let mut output = String::new();
        let mut truncated = false;
        let mut codes = vec![];
        let mut notes: Vec<String> = vec![];
        for (idx, stage) in stages.iter().enumerate() {
            let result = self.run_one(stage, way, deadline, cancel);
            let ok = result.code == Some(0);
            let last = idx + 1 == stages.len();
            let started = idx > 0 || result.started;
            let mut text = if stages.len() == 1 {
                result.text
            } else {
                format!("Check {}/{} · {}", idx + 1, stages.len(), result.text)
            };
            if result.task.is_some() && !last {
                text.push_str("\nThe checks after it were not started.");
            }
            if let Some(code) = result.code {
                codes.push(code);
            }
            notes.extend(result.note.filter(|note| !notes.contains(note)));
            let too_long = output.len() + text.len() + 1 > OUTPUT;
            truncated |= result.truncated || too_long;
            if !ok || last && too_long {
                output.insert_str(0, &format!("{text}\n"));
            } else if output.len() < OUTPUT {
                output.push_str(&text);
                output.push('\n');
            }
            output.truncate(output.floor_char_boundary(OUTPUT));
            if !ok || last {
                let note = (!notes.is_empty()).then(|| notes.join("\n"));
                let moved = result.task.is_some();
                return json!({"ok":ok || moved,"note":note,"test_tail":result.test_tail,"text":output.trim_end(),"exit_code":result.code,"exit_codes":codes,
                    "elapsed":start.elapsed().as_secs_f64(),"reason":result.reason,"origin":"shell","task":result.task,
                    "dispatched":started,"acted":started,"truncated":truncated,"uncertain":result.uncertain,
                    "category":if result.uncertain{"uncertain"}else if result.reason=="launch_failed"{"failed"}else if moved{"ok"}else{result.reason}});
            }
        }
        unreachable!("a validated command has a stage")
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use rustix::fs::{CWD, FileType, Mode, mknodat};
    use std::{fs, os::unix::fs::symlink};

    #[test]
    fn what_a_command_puts_at_its_output_is_not_read() {
        let place = tempfile::tempdir().unwrap();
        let place = place.path().canonicalize().unwrap();
        let (scratch, private) = (place.join("scratch"), place.join("private"));
        fs::create_dir(&private).unwrap();
        let output = Output::new(Some(&scratch)).unwrap();
        let path = output.path().to_owned();
        let secret = private.join(path.file_name().unwrap());
        fs::write(&secret, "secret").unwrap();
        let read = || (output.from(0, u64::MAX).0, output.tail(100), output.len());
        fs::write(&path, "printed").unwrap();
        assert_eq!(read(), ("printed".to_owned(), "printed".to_owned(), 7));

        let nothing = (String::new(), String::new(), 0);
        fs::remove_file(&path).unwrap();
        symlink(&secret, &path).unwrap();
        assert_eq!(read(), nothing);
        fs::remove_file(&path).unwrap();
        mknodat(CWD, &path, FileType::Fifo, Mode::RUSR | Mode::WUSR, 0).unwrap();
        assert_eq!(read(), nothing); // and nobody waits for it
        fs::remove_file(&path).unwrap();
        let folder = path.parent().unwrap();
        fs::remove_dir(folder).unwrap();
        symlink(&private, folder).unwrap();
        assert_eq!(read(), nothing);
        drop(output);
        assert_eq!(fs::read_to_string(secret).unwrap(), "secret");
    }
}
