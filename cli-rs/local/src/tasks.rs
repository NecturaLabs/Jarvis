//! Commands that go on beside the chat. Each has a file with all that it prints, from its first
//! byte. When one ends, a notice waits for the model: for its next step, or for a turn that begins
//! by itself.
use crate::{
    Error, Local, Result,
    process::{Output, Tree},
    quoted,
};
use regex::{Regex, RegexBuilder};
use serde_json::{Value, json};
use std::{
    path::{Path, PathBuf},
    process::Child,
    sync::{
        Arc, Condvar, Mutex, MutexGuard,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

/// How many commands may be sent to the background at once: more than any work needs, against a loop.
pub const MOST: usize = 20;
/// How long one may run there.
pub(crate) const LONGEST: Duration = Duration::from_secs(4 * 3600);
/// How often one is looked at.
const PAUSE: Duration = Duration::from_millis(100);
/// How much of what was printed last a notice holds.
const LAST_WORDS: usize = 2_000;
const ALL_IS_IN: &str = "All it printed is in ";
/// Stands where something was left out of a notice.
const LEFT_OUT: &str = " [...] ";
/// Lines that match a watched pattern: how often they are told, how many at once and in all.
const TOLD_EVERY: Duration = Duration::from_secs(1);
const TOLD_AT_ONCE: usize = 20;
const TOLD_IN_ALL: usize = 100;

/// What the program around a chat learns of its commands.
#[derive(Clone, Debug, PartialEq)]
pub enum Event {
    /// The newest line of the command that the chat waits for.
    Line(String),
    /// A command in the background began, or ended: its ID, its command and how it is.
    Task(String, String, &'static str),
    /// Something waits for the model.
    Notice,
}
type Listener = Arc<dyn Fn(Event) + Send + Sync>;
pub type Guard = Arc<dyn Fn() -> bool + Send + Sync>;
/// How often it is asked whether a command may go on.
const ASKED_EVERY: Duration = Duration::from_secs(1);
/// The folder in the scratch folder of a chat that holds what its commands print.
pub(crate) const PRINTED: &str = "commands";

/// The beginning and the end of a text, if it has more than `most` characters.
fn ends(text: &str, most: usize) -> String {
    let count = text.chars().count();
    if count <= most {
        return text.to_owned();
    }
    let room = most.saturating_sub(LEFT_OUT.len());
    let start = text.chars().take(room / 2);
    let end = text.chars().skip(count - (room - room / 2));
    start.chain(LEFT_OUT.chars()).chain(end).collect()
}

/// A notice in at most `most` characters. How the command ended, the file with all that it printed and the last
/// of that stay as long as there is room.
pub fn shortened(notice: &str, most: usize) -> String {
    if notice.chars().count() <= most {
        return notice.to_owned();
    }
    let parts = notice.find(&format!("\n{ALL_IS_IN}")).and_then(|at| {
        let (head, printed) = (&notice[..at], &notice[at + 1..]);
        let (file, last) = printed.split_once('\n')?;
        let room = most.checked_sub(file.chars().count() + 2)?;
        Some((head, file, last, room))
    });
    let Some((head, file, last, room)) = parts else {
        return ends(notice, most);
    };
    let head = ends(
        head,
        (room / 3).max(room.saturating_sub(last.chars().count())),
    );
    let room = room - head.chars().count();
    let count = last.chars().count();
    let last: String = if count > room {
        let kept = room.saturating_sub(LEFT_OUT.len());
        LEFT_OUT
            .chars()
            .chain(last.chars().skip(count - kept))
            .take(room)
            .collect()
    } else {
        last.to_owned()
    };
    format!("{head}\n{file}\n{last}")
}

/// All of a chat's background commands. A clone is the same list.
#[derive(Clone, Default)]
pub struct Tasks(Arc<Shared>);

#[derive(Default)]
struct Shared {
    table: Mutex<Table>,
    ended: Condvar,
    listener: Mutex<Option<Listener>>,
    /// How long one may run, if not `LONGEST`.
    longest: Mutex<Option<Duration>>,
    /// Whether the chat may still have commands, whoever is signed in by now.
    guard: Mutex<Option<Guard>>,
    /// The user wants the command that the chat waits for in the background.
    hand_off: AtomicBool,
}

#[derive(Default)]
struct Table {
    tasks: Vec<Task>,
    notices: Vec<(String, String)>,
    begun: usize,
    closed: bool,
    cut: usize,
}

/// What a command needs for as long as it runs, such as its way out of a sandbox.
pub(crate) trait Beside: Send {
    /// Whether the command is to end now.
    fn is_shut(&self) -> bool;
    /// The command is over. Returns what the other side has to say about it.
    fn end(self: Box<Self>) -> Option<String>;
}

/// One that runs, for whoever shows it.
#[derive(Clone, Debug, PartialEq)]
pub struct Shown {
    pub id: String,
    pub command: String,
    /// The newest line that it printed, or "".
    pub line: String,
    pub began: Instant,
}

struct Task {
    id: String,
    beside: Option<Box<dyn Beside>>,
    command: String,
    file: PathBuf,
    began: Instant,
    /// How far `command_output` told it.
    told: u64,
    /// It may hold a password.
    private: bool,
    /// What a command left running that is over itself, such as a server started with `&`.
    leftover: bool,
    stop: Arc<AtomicBool>,
    over: Option<Over>,
}

struct Over {
    /// `ended`, `stopped`, `timeout`, `too_much` or `limit`.
    how: &'static str,
    code: Option<i32>,
    took: Duration,
}

/// A command on its way to the background.
pub(crate) struct Moving {
    pub command: String,
    pub child: Option<Child>,
    pub tree: Tree,
    pub output: Output,
    pub began: Instant,
    pub watch: Option<Regex>,
    /// How much of what it printed was shown already.
    pub told: u64,
    pub private: bool,
    /// Whether it may go on, such as while its folder is trusted.
    pub standing: Guard,
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn span(time: Duration) -> String {
    match time.as_secs() {
        seconds @ 0..60 => format!("{seconds} s"),
        seconds @ 60..3600 => format!("{} min {} s", seconds / 60, seconds % 60),
        seconds => format!("{} h {} min", seconds / 3600, seconds / 60 % 60),
    }
}

impl Over {
    fn said(&self) -> String {
        let took = span(self.took);
        match (self.how, self.code) {
            ("stopped", _) => format!("was stopped after {took}"),
            ("timeout", _) => format!("was stopped at its time limit of {took}"),
            ("limit", _) => format!("was stopped after {took}: a limit was reached"),
            ("too_much", _) => format!("was stopped after {took}: it printed too much"),
            (_, Some(code)) => format!("ended with exit {code} after {took}"),
            _ => format!("ended after {took}"),
        }
    }
    fn state(&self) -> &'static str {
        match (self.how, self.code) {
            ("ended", Some(0) | None) => "completed",
            ("ended", _) => "failed",
            ("stopped", _) => "cancelled",
            _ => "timeout",
        }
    }
}

impl Task {
    fn running(&self) -> bool {
        self.over.is_none()
    }
    fn how(&self) -> String {
        match &self.over {
            Some(over) => over.said(),
            None => format!("is running for {}", span(self.began.elapsed())),
        }
    }
}

impl Tasks {
    pub fn listen(&self, listener: impl Fn(Event) + Send + Sync + 'static) {
        *lock(&self.0.listener) = Some(Arc::new(listener));
    }
    /// What has to hold for this chat to have commands. Where it does not, they end untold.
    pub fn guard(&self, guard: Guard) {
        *lock(&self.0.guard) = Some(guard);
    }
    /// How long one may run from now on.
    pub fn limit(&self, longest: Duration) {
        *lock(&self.0.longest) = Some(longest);
    }
    pub(crate) fn longest(&self) -> Duration {
        lock(&self.0.longest).unwrap_or(LONGEST)
    }
    fn permitted(&self) -> bool {
        let guard = lock(&self.0.guard).clone();
        guard.is_none_or(|guard| guard())
    }
    pub(crate) fn tell(&self, event: Event) {
        let listener = lock(&self.0.listener).clone();
        if let Some(listener) = listener {
            listener(event);
        }
    }

    /// Let the command that the chat waits for go on in the background.
    pub fn hand_off(&self) {
        self.0.hand_off.store(true, Ordering::Release);
        self.0.ended.notify_all();
    }
    /// Whether the user asked for that since the last look.
    pub(crate) fn handed_off(&self) -> bool {
        self.0.hand_off.swap(false, Ordering::AcqRel)
    }

    /// The notices that wait, each once.
    pub fn notices(&self) -> Vec<String> {
        let notices = std::mem::take(&mut lock(&self.0.table).notices);
        if notices.is_empty() || !self.permitted() {
            return vec![];
        }
        notices.into_iter().map(|(_, text)| text).collect()
    }
    /// Notices that were taken and reached nobody. They wait again, before any newer one.
    pub fn untold(&self, notices: Vec<String>) {
        let mut table = lock(&self.0.table);
        let late = notices.into_iter().map(|text| (String::new(), text));
        table.notices.splice(0..0, late);
    }
    pub fn has_notices(&self) -> bool {
        !lock(&self.0.table).notices.is_empty()
    }

    /// The ID, the command and the state of each one that runs.
    pub fn running(&self) -> Vec<(String, String, String)> {
        let table = lock(&self.0.table);
        let running = table.tasks.iter().filter(|task| task.running());
        running
            .map(|task| (task.id.clone(), task.command.clone(), task.how()))
            .collect()
    }

    /// The same for whoever shows them, with the newest line of each.
    pub fn shown(&self) -> Vec<Shown> {
        let table = lock(&self.0.table);
        let running = table.tasks.iter().filter(|task| task.running());
        let shown = running.map(|task| Shown {
            id: task.id.clone(),
            command: task.command.clone(),
            line: if task.private {
                String::new()
            } else {
                newest(&task.file)
            },
            began: task.began,
        });
        shown.collect()
    }

    /// Stop one by its ID. Whether it ran.
    pub fn stop(&self, id: &str) -> bool {
        let table = lock(&self.0.table);
        let task = table.tasks.iter().find(|task| task.id == id);
        task.is_some_and(|task| {
            task.stop.store(true, Ordering::Release);
            task.running()
        })
    }

    /// End them all, for a chat that is closed. The next one begins with none.
    pub fn close(&self) {
        let mut table = lock(&self.0.table);
        table.closed = true;
        table.notices.clear();
        table.cut += (table.tasks.iter()).filter(|task| task.running()).count();
        for task in &table.tasks {
            task.stop.store(true, Ordering::Release);
        }
        let until = Instant::now() + Duration::from_secs(3);
        while table.tasks.iter().any(Task::running) {
            let left = until.saturating_duration_since(Instant::now());
            if left.is_zero() {
                break;
            }
            table = match self.0.ended.wait_timeout(table, left) {
                Ok((table, _)) => table,
                Err(poisoned) => poisoned.into_inner().0,
            };
        }
        table.tasks.clear();
        table.closed = false;
    }

    /// How many ended because their chat was closed, since the last look.
    pub fn closed(&self) -> usize {
        std::mem::take(&mut lock(&self.0.table).cut)
    }

    /// Why no further command can be sent to the background now.
    pub(crate) fn full(&self) -> Option<String> {
        let table = lock(&self.0.table);
        let running: Vec<_> = (table.tasks.iter())
            .filter(|task| task.running() && !task.leftover)
            .map(|task| task.id.as_str())
            .collect();
        (running.len() >= MOST).then(|| {
            format!(
                "Not started. {} commands run in the background already: {}. Wait for one with command_output, or end one with stop_command.",
                running.len(),
                running.join(", ")
            )
        })
    }

    /// Keeps what a command needs until it is over: its sandbox, which only Linux has.
    #[cfg_attr(not(target_os = "linux"), allow(dead_code))]
    pub(crate) fn holds(&self, id: &str, beside: Box<dyn Beside>) {
        let mut table = lock(&self.0.table);
        let task = table.tasks.iter_mut().find(|task| task.id == id);
        match task.filter(|task| task.running()) {
            Some(task) => task.beside = Some(beside),
            None => {
                drop(table);
                beside.end();
            }
        }
    }
    fn is_shut(&self, id: &str) -> bool {
        let table = lock(&self.0.table);
        let task = table.tasks.iter().find(|task| task.id == id);
        task.and_then(|task| task.beside.as_ref())
            .is_some_and(|beside| beside.is_shut())
    }

    /// Take a command over. Returns its ID.
    pub(crate) fn add(&self, moving: Moving) -> String {
        let stop = Arc::new(AtomicBool::new(false));
        let leftover = moving.child.is_none();
        let mut table = lock(&self.0.table);
        table.begun += 1;
        let id = format!("b{}", table.begun);
        stop.store(table.closed, Ordering::Release);
        table.tasks.push(Task {
            id: id.clone(),
            beside: None,
            command: moving.command.clone(),
            file: moving.output.path().to_owned(),
            began: moving.began,
            told: moving.told,
            private: moving.private,
            leftover,
            stop: stop.clone(),
            over: None,
        });
        drop(table);
        if !leftover {
            self.tell(Event::Task(id.clone(), moving.command.clone(), "running"));
        }
        let (tasks, name) = (self.clone(), id.clone());
        std::thread::spawn(move || tasks.keep(&name, moving, &stop));
        id
    }

    /// Owns a command until it is over.
    fn keep(&self, id: &str, mut moving: Moving, stop: &AtomicBool) {
        let mut watched = (moving.watch.take()).map(|watch| Watched::new(watch, moving.told));
        let mut asked = Instant::now();
        let longest = self.longest();
        let (how, code) = loop {
            // Looked at first, so that all it printed is told before its end.
            let status = (moving.child.as_mut()).map(|child| moving.tree.ended(child));
            if let Some(watched) = &mut watched {
                let over = !matches!(status, Some(Ok(None)));
                if let Some(lines) = watched.look(&moving.output, over) {
                    self.notice(id, |task| {
                        format!(
                            "Background command {id} printed what you watch for. It {}.\nCommand: {}\n{lines}",
                            task.how(),
                            task.command
                        )
                    });
                }
            }
            match status {
                Some(Ok(Some(code))) => break ("ended", Some(code)),
                Some(Err(_)) => break ("ended", None),
                None if !moving.tree.alive() => break ("ended", None),
                _ => {}
            }
            let long = moving.began.elapsed() >= longest && moving.child.is_some();
            let shut = asked.elapsed() >= ASKED_EVERY && {
                asked = Instant::now();
                !(moving.standing)() || !self.permitted()
            };
            let how = if shut || stop.load(Ordering::Acquire) {
                "stopped"
            } else if long {
                "timeout"
            } else if moving.output.too_much() {
                "too_much"
            } else if self.is_shut(id) {
                "limit"
            } else {
                std::thread::sleep(PAUSE);
                continue;
            };
            moving.tree.kill(moving.child.as_mut());
            break (how, None);
        };
        moving.output.keep(!moving.private);
        let over = Over {
            how,
            code,
            took: moving.began.elapsed(),
        };
        let state = over.state();
        let beside = {
            let mut table = lock(&self.0.table);
            let task = table.tasks.iter_mut().find(|task| task.id == id);
            task.and_then(|task| task.beside.take())
        };
        // Asked without the lock: the other side may take a moment.
        let said = beside.and_then(|beside| beside.end());
        let mut last = if moving.private {
            HIDDEN.into()
        } else {
            match moving.output.tail(LAST_WORDS) {
                text if text.is_empty() => "It printed nothing.".into(),
                text => {
                    let file = moving.output.path().display();
                    format!("{ALL_IS_IN}{file}. The end of it:\n{text}")
                }
            }
        };
        if let Some(said) = said {
            last = format!("{said}\n{last}");
        }
        let mut table = lock(&self.0.table);
        let closed = table.closed;
        let Some(task) = table.tasks.iter_mut().find(|task| task.id == id) else {
            return;
        };
        task.over = Some(over);
        let (leftover, command, how_said) = (task.leftover, task.command.clone(), task.how());
        // Who stopped it knows. What a command left behind was never waited for.
        let news = !leftover && !closed && how != "stopped";
        if news {
            // Together with its end, so whoever waits for that takes this along.
            let text = format!("Background command {id} {how_said}.\nCommand: {command}\n{last}");
            table.notices.push((id.to_owned(), text));
        }
        drop(table);
        self.0.ended.notify_all();
        if !leftover && !closed {
            self.tell(Event::Task(id.to_owned(), command.clone(), state));
        }
        if news {
            self.tell(Event::Notice);
        }
        // What it started and left running stays until the chat closes, as `&` does in a command.
        if how == "ended" && !leftover && moving.tree.alive() {
            self.add(Moving {
                child: None,
                command,
                told: 0,
                began: Instant::now(),
                ..moving
            });
        }
    }

    fn notice(&self, id: &str, text: impl FnOnce(&Task) -> String) {
        let mut table = lock(&self.0.table);
        if table.closed {
            return;
        }
        let Some(task) = table.tasks.iter().find(|task| task.id == id) else {
            return;
        };
        let text = text(task);
        table.notices.push((id.to_owned(), text));
        drop(table);
        self.tell(Event::Notice);
    }
}

pub(crate) const HIDDEN: &str = "Shell output hidden: possible password input.";

/// Looks for lines that the model wants to know of.
struct Watched {
    pattern: Regex,
    at: u64,
    rest: String,
    lines: Vec<String>,
    told: usize,
    last: Option<Instant>,
}

impl Watched {
    fn new(pattern: Regex, at: u64) -> Self {
        Self {
            pattern,
            at,
            rest: String::new(),
            lines: vec![],
            told: 0,
            last: None,
        }
    }
    /// What to tell now, if anything.
    fn look(&mut self, output: &Output, over: bool) -> Option<String> {
        if self.told >= TOLD_IN_ALL {
            return None;
        }
        let (new, at) = output.from(self.at, 1 << 20);
        self.at = at;
        self.rest.push_str(&new);
        if over && !self.rest.is_empty() {
            self.rest.push('\n');
        }
        while let Some((line, rest)) = self.rest.split_once('\n') {
            if self.pattern.is_match(line) {
                self.lines.push(line.trim_end().chars().take(400).collect());
            }
            self.rest = rest.to_owned();
        }
        // One line that never ends is no reason to hold all of it.
        let long = self.rest.len().saturating_sub(16 * 1024);
        self.rest.drain(..self.rest.ceil_char_boundary(long));
        let soon = self.last.is_some_and(|last| last.elapsed() < TOLD_EVERY);
        if self.lines.is_empty() || soon && !over {
            return None;
        }
        self.last = Some(Instant::now());
        let lines = std::mem::take(&mut self.lines);
        self.told += lines.len();
        let mut said = lines[..lines.len().min(TOLD_AT_ONCE)].join("\n");
        if lines.len() > TOLD_AT_ONCE {
            said.push_str(&format!(
                "\n(and {} more lines)",
                lines.len() - TOLD_AT_ONCE
            ));
        }
        if self.told >= TOLD_IN_ALL {
            said.push_str("\n(That is often. No further lines are told, only its end.)");
        }
        Some(said)
    }
}

pub(crate) fn pattern(words: &str) -> Result<Regex> {
    RegexBuilder::new(words)
        .size_limit(1 << 20)
        .build()
        .map_err(|_| Error::invalid("watch is no regular expression, or too large a one."))
}

/// Ends the commands with the chat they belong to, unless they are kept elsewhere, too.
pub(crate) struct Owner(pub Tasks, pub bool);
impl Drop for Owner {
    fn drop(&mut self) {
        if self.1 {
            self.0.close();
        }
    }
}

/// The newest line that says anything, of the end of a file.
fn newest(file: &Path) -> String {
    let length = Output::length(file);
    let (tail, _) = Output::read(file, length.saturating_sub(600), 600);
    let mut lines = tail.rsplit(['\n', '\r']);
    let line = lines.find(|line| !line.trim().is_empty());
    let line = line.unwrap_or_default().trim();
    line.chars().filter(|c| !c.is_control()).take(200).collect()
}

impl Local {
    /// What a background command printed since the last look, after waiting for its end if asked to.
    pub(crate) fn command_output(&self, args: &Value, cancel: &AtomicBool) -> Result<Value> {
        let id = args["id"].as_str().unwrap_or_default();
        let wait = Duration::from_secs(args["wait_s"].as_u64().unwrap_or(0));
        let shared = &self.tasks.0.0;
        let until = Instant::now() + wait;
        let mut table = lock(&shared.table);
        loop {
            let Some(at) = table.tasks.iter().position(|task| task.id == id) else {
                return Err(unknown(id, &table));
            };
            let left = until.saturating_duration_since(Instant::now());
            let handed = self.tasks.0.handed_off();
            // A line that is watched for is what the wait was for.
            let news = table.notices.iter().any(|(of, _)| of == id);
            if !table.tasks[at].running()
                || news
                || left.is_zero()
                || handed
                || cancel.load(Ordering::Relaxed)
            {
                break;
            }
            table = match shared.ended.wait_timeout(table, left.min(PAUSE)) {
                Ok((table, _)) => table,
                Err(poisoned) => poisoned.into_inner().0,
            };
        }
        if cancel.load(Ordering::Relaxed) {
            return Err(Error::cancelled());
        }
        Ok(told(&mut table, id, self.budget))
    }

    pub(crate) fn stop_command(&self, args: &Value) -> Result<Value> {
        let id = args["id"].as_str().unwrap_or_default();
        let shared = &self.tasks.0.0;
        let mut table = lock(&shared.table);
        let Some(at) = table.tasks.iter().position(|task| task.id == id) else {
            return Err(unknown(id, &table));
        };
        table.tasks[at].stop.store(true, Ordering::Release);
        let until = Instant::now() + Duration::from_secs(5);
        while table.tasks[at].running() && Instant::now() < until {
            table = match shared.ended.wait_timeout(table, PAUSE) {
                Ok((table, _)) => table,
                Err(poisoned) => poisoned.into_inner().0,
            };
        }
        let mut out = told(&mut table, id, self.budget);
        out["acted"] = json!(true);
        Ok(out)
    }
}

fn unknown(id: &str, table: &Table) -> Error {
    let ids: Vec<_> = table.tasks.iter().map(|task| task.id.as_str()).collect();
    let known = if ids.is_empty() {
        "This chat has started none.".to_owned()
    } else {
        format!("There are {}.", ids.join(", "))
    };
    Error::invalid(&format!("No background command {id}. {known}"))
}

/// What one printed that was not told yet, and how it is.
fn told(table: &mut Table, id: &str, budget: usize) -> Value {
    let Some(at) = table.tasks.iter().position(|task| task.id == id) else {
        return Value::Null;
    };
    let task = &mut table.tasks[at];
    let (running, how) = (task.running(), task.how());
    let from = task.told;
    let (mut text, end) = Output::read(&task.file, from, u64::MAX);
    task.told = end;
    let room = budget.saturating_sub(600);
    let long = quoted(&text).chars().count() > room;
    if long {
        text = Output::shorten(&text, room, &task.file);
    }
    if task.private {
        text = HIDDEN.into();
    }
    let code = task.over.as_ref().and_then(|over| over.code);
    let nothing = match (text.trim().is_empty(), from) {
        (true, 0) => " It printed nothing so far.",
        (true, _) => " Nothing new since the last look.",
        (false, 0) => "",
        (false, _) => " This is what is new since the last look.",
    };
    let more = if running {
        " You are told when it ends."
    } else {
        ""
    };
    let mut note = format!("Background command {id} {how}.{nothing}{more}");
    if !task.private {
        note.push_str(&format!(" All it printed: {}", task.file.display()));
    }
    if !running || !long {
        // Its end is known now, or each line that is watched for.
        table.notices.retain(|(of, _)| of != id);
    }
    json!({"ok":true,"text":text.trim_end(),"note":note,"origin":"shell","running":running,"exit_code":code,"truncated":false})
}

/// The folder that holds what commands print.
pub(crate) fn folder(scratch: Option<&Path>) -> PathBuf {
    if let Some(scratch) = scratch {
        return scratch.join(PRINTED);
    }
    let folder = std::env::temp_dir();
    // It may be a link itself, and what is printed is read through none.
    #[cfg(unix)]
    let folder = folder.canonicalize().unwrap_or(folder);
    folder
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_long_notice_keeps_how_it_ended_its_file_and_its_last_words() {
        let title = "Background command b1 ended with exit 1.";
        let file = format!("{ALL_IS_IN}/scratch/commands/b1.txt. The end of it:");
        let last = format!("{}\nerror: the disk is full", "x".repeat(LAST_WORDS));
        let script = "é".repeat(20_000);
        let notice = format!("{title}\nCommand: {script}\n{file}\n{last}");
        for most in [4_000, 1_000, 400] {
            let short = shortened(&notice, most);
            assert!(short.chars().count() <= most, "{most}");
            assert!(short.starts_with(title), "{short}");
            assert!(short.contains(&file) && short.contains(LEFT_OUT), "{short}");
            assert!(short.ends_with("the disk is full"), "{short}");
        }
        assert_eq!(shortened(title, 100), title);
        assert!(shortened(&notice, 60).chars().count() <= 60);
        let silent = format!("{title}\nCommand: {script}\nIt printed nothing.");
        let short = shortened(&silent, 300);
        assert!(short.starts_with(title) && short.ends_with("It printed nothing."));
    }
}
