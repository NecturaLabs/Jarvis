//! The processes of this PC, as Linux lists them in `/proc`.

use std::{
    cell::RefCell,
    collections::HashMap,
    fs, io,
    path::{Path, PathBuf},
    time::Duration,
};

use jarvis_tools_desktop::text::folded;
use jarvis_tools_web::text::is_space;
use rustix::io::Errno;

use crate::{
    bounded::within,
    facts::FACTS,
    names::{file_name, from_bytes, last_part, printable},
};

/// The flag of a kernel thread, and the process that starts them (`linux/sched.h`).
const KERNEL_THREAD: u64 = 0x0020_0000;
const KERNEL_THREADS: u32 = 2;
// Fields of `stat`, counted after the command name, which may hold spaces and brackets.
const PARENT: usize = 1;
const SESSION: usize = 3;
const FLAGS: usize = 6;
const USED: [usize; 2] = [11, 12]; // in programs and in the kernel for them
const STARTED: usize = 19;
/// How long each command line is waited for once another hung. Linux gives one far sooner.
const A_MOMENT: Duration = Duration::from_millis(50);

pub struct Process {
    pub pid: u32,
    pub parent: u32,
    /// The process that leads its session, such as the shell in a terminal.
    pub session: u32,
    users: Vec<u32>,
    /// The command name, which the kernel cuts.
    pub command: String,
    /// When it started, in ticks since the PC did.
    pub started: u64,
    pub kernel: bool,
    pub state: String,
    /// Ticks it had a processor for.
    pub used: u64,
    threads: u64,
}

impl Process {
    /// Whether it has ended and only its number is left.
    pub fn has_ended(&self) -> bool {
        self.state == "Z" || self.state == "X"
    }

    /// Its state, but for a program whose first thread ended while others run: that one goes on.
    pub fn condition(&self) -> &str {
        if self.state == "Z" && self.threads > 1 {
            "S"
        } else {
            &self.state
        }
    }

    /// Whether it runs as `user` with no rights of another.
    pub fn is_of(&self, user: u32) -> bool {
        !self.users.is_empty() && self.users.iter().all(|one| *one == user)
    }
}

/// Every process that could be read, in the order of the folder.
pub struct Table {
    folder: PathBuf,
    processes: Vec<Process>,
    places: HashMap<u32, usize>,
    /// How long command lines are waited for. Without it, for as long as they take.
    wait: Option<Duration>,
    /// Those that were read, with nothing for one that did not come in time.
    lines: RefCell<HashMap<u32, Option<Vec<String>>>>,
}

impl Table {
    /// To be read within a time from outside: a command line can hang in Linux itself.
    pub fn read(folder: &Path) -> Self {
        let named = fs::read_dir(folder).into_iter().flatten().flatten();
        let numbers = named.filter_map(|entry| {
            let name = entry.file_name().into_string().ok()?;
            let digits = name.bytes().all(|c| c.is_ascii_digit());
            digits.then(|| name.parse().ok()).flatten()
        });
        Self::with(folder, numbers)
    }

    /// The same, which waits only so long for command lines, whatever hangs.
    pub fn read_in_time(folder: &Path) -> Self {
        Self {
            wait: Some(Duration::from_secs_f64(FACTS.watch.process_s)),
            ..Self::read(folder)
        }
    }

    /// One process alone, if it could be read.
    pub fn of(folder: &Path, pid: u32) -> Self {
        Self::with(folder, [pid].into_iter())
    }

    fn with(folder: &Path, numbers: impl Iterator<Item = u32>) -> Self {
        let read = |pid| process(folder, pid, |file| Ok(text(file))).ok().flatten();
        let processes: Vec<_> = numbers.filter_map(read).collect();
        let places = processes.iter().enumerate();
        Self {
            folder: folder.to_owned(),
            places: places.map(|(place, one)| (one.pid, place)).collect(),
            processes,
            wait: None,
            lines: RefCell::default(),
        }
    }

    pub fn iter(&self) -> impl Iterator<Item = &Process> {
        self.processes.iter()
    }

    pub fn get(&self, pid: u32) -> Option<&Process> {
        self.places.get(&pid).map(|place| &self.processes[*place])
    }

    /// `pid` and what started it, the nearest first.
    pub fn chain(&self, pid: u32) -> Vec<u32> {
        let mut chain = Vec::new();
        let mut at = self.get(pid);
        while let Some(process) = at.filter(|process| !chain.contains(&process.pid)) {
            chain.push(process.pid);
            at = self.get(process.parent);
        }
        chain
    }

    /// The words of its command line, without empty ones. Nothing when it hangs.
    pub fn arguments(&self, pid: u32) -> Option<Vec<String>> {
        if let Some(read) = self.lines.borrow().get(&pid) {
            return read.clone();
        }
        let file = self.file(pid, "cmdline");
        let read = match self.wait {
            None => Some(words(&file)),
            Some(wait) => self.words_in(wait, file),
        };
        self.lines.borrow_mut().insert(pid, read.clone());
        read
    }

    /// The first that hangs may take all of `wait`, and each later one a moment.
    fn words_in(&self, wait: Duration, file: PathBuf) -> Option<Vec<String>> {
        let lines = self.lines.borrow();
        let hung = lines.values().filter(|read| read.is_none()).count();
        let wait = if hung == 0 { wait } else { A_MOMENT };
        within(
            format!("command line {}", file.display()),
            wait,
            move || words(&file),
        )
    }

    /// The name of the file it runs.
    pub fn executable(&self, pid: u32) -> String {
        use std::os::unix::ffi::OsStrExt as _;

        let Ok(file) = fs::read_link(self.file(pid, "exe")) else {
            return String::new();
        };
        let file = from_bytes(file.as_os_str().as_bytes());
        let name = file_name(&file);
        name.strip_suffix(" (deleted)").unwrap_or(name).to_owned()
    }

    /// The last part of its control group: the unit that holds it.
    pub fn unit(&self, pid: u32) -> String {
        let groups = text(&self.file(pid, "cgroup"));
        let groups = groups.trim_matches(is_space);
        groups.rsplit('/').next().unwrap_or_default().to_owned()
    }

    /// The bytes of memory it holds, 0 when that cannot be read.
    pub fn memory(&self, pid: u32, page: u64) -> u64 {
        let sizes = text(&self.file(pid, "statm"));
        let pages = sizes.split(is_space).filter(|size| !size.is_empty()).nth(1);
        pages
            .and_then(|pages| pages.parse().ok())
            .map_or(0, |pages: u64| pages * page)
    }

    /// What it is called: its command, the file it runs, and the first word of its command line. A
    /// script has its own name too.
    pub fn names(&self, process: &Process) -> Vec<String> {
        let arguments = self.arguments(process.pid).unwrap_or_default();
        let mut names = vec![process.command.clone(), self.executable(process.pid)];
        if let Some(first) = arguments.first() {
            names.push(last_part(first.strip_prefix('-').unwrap_or(first)).to_owned());
        }
        if let Some(script) = arguments.get(1).filter(|word| !word.starts_with('-')) {
            // The kernel names a script after its file.
            let script = last_part(script);
            if script
                .chars()
                .take(FACTS.limits.command)
                .eq(process.command.chars())
            {
                names.push(script.to_owned());
            }
        }
        names.retain(|name| !name.is_empty());
        names
    }

    /// The one name a process is shown and asked about by.
    pub fn program(&self, process: &Process) -> String {
        const WINDOWS: &str = ".exe";
        let arguments = self.arguments(process.pid).unwrap_or_default();
        let first = arguments.first().map_or("", |first| last_part(first));
        let runs = self.executable(process.pid);
        let name = if folded(first).ends_with(WINDOWS) {
            let end = first.char_indices().rev().nth(WINDOWS.len() - 1);
            &first[..end.map_or(0, |(end, _)| end)]
        } else if runs != process.command && runs.starts_with(&process.command) {
            &runs // the command name was cut
        } else {
            &process.command
        };
        let name = printable(name, FACTS.limits.program);
        if name.is_empty() {
            process.pid.to_string()
        } else {
            name
        }
    }

    fn file(&self, pid: u32, name: &str) -> PathBuf {
        self.folder.join(pid.to_string()).join(name)
    }
}

/// The words of a command line, without empty ones.
fn words(file: &Path) -> Vec<String> {
    let line = fs::read(file).unwrap_or_default();
    line.split(|byte| *byte == 0)
        .filter(|word| !word.is_empty())
        .map(from_bytes)
        .collect()
}

/// A file of `/proc`, empty once its process is gone.
fn text(file: &Path) -> String {
    let bytes = fs::read(file).unwrap_or_default();
    String::from_utf8_lossy(&bytes)
        .replace("\r\n", "\n")
        .replace('\r', "\n")
}

/// A process as it is now, or nothing once it is gone. An error says nothing about whether it runs.
pub fn now(folder: &Path, pid: u32) -> io::Result<Option<Process>> {
    process(folder, pid, |file| match fs::read(file) {
        Ok(bytes) => Ok(String::from_utf8_lossy(&bytes).into_owned()),
        // One that ends while it is read gives "not found" or "no such process".
        Err(error)
            if error.kind() == io::ErrorKind::NotFound
                || error.raw_os_error() == Some(Errno::SRCH.raw_os_error()) =>
        {
            Ok(String::new())
        }
        Err(error) => Err(error),
    })
}

fn process(
    folder: &Path,
    pid: u32,
    read: impl Fn(&Path) -> io::Result<String>,
) -> io::Result<Option<Process>> {
    let file = |name| read(&folder.join(pid.to_string()).join(name));
    let stat = file("stat")?;
    if stat.is_empty() {
        return Ok(None);
    }
    Ok(parsed(pid, &stat, &file("status")?))
}

fn parsed(pid: u32, stat: &str, status: &str) -> Option<Process> {
    let (head, tail) = stat.rsplit_once(')')?;
    let fields: Vec<_> = tail
        .split(is_space)
        .filter(|field| !field.is_empty())
        .collect();
    let number = |field: usize| fields.get(field)?.parse::<u64>().ok();
    let mut users = status.lines().filter_map(|line| {
        let users = line.strip_prefix("Uid:")?.split(is_space);
        let users = users.filter(|user| !user.is_empty());
        let users: Vec<_> = users.map(|user| user.parse().ok()).collect::<Option<_>>()?;
        (!users.is_empty()).then_some(users)
    });
    let users = users.next_back()?;
    let threads = status.lines().find_map(|line| {
        let threads = line.strip_prefix("Threads:")?;
        threads.trim_matches(is_space).parse().ok()
    });
    let parent = u32::try_from(number(PARENT)?).ok()?;
    let session = u32::try_from(number(SESSION)?).ok()?;
    let [in_programs, in_kernel] = USED;
    Some(Process {
        pid,
        parent,
        session,
        users,
        command: head
            .split_once('(')
            .map_or("", |(_, command)| command)
            .to_owned(),
        started: number(STARTED)?,
        kernel: number(FLAGS)? & KERNEL_THREAD != 0 || [pid, parent].contains(&KERNEL_THREADS),
        state: (*fields.first()?).to_owned(),
        used: number(in_programs)? + number(in_kernel)?,
        threads: threads.unwrap_or(1),
    })
}
