//! The sandbox the engine works in for one request, and that of its commands.
//!
//! The engine sees the programs of the web chat, the profile's workspace and a private folder of
//! its own. It has no network and nothing else of the profile. Its commands run in a second
//! sandbox, which it builds itself from the file written here (ADR 0071): they see the workspace
//! and none of the engine's private files, sockets or processes.

use std::{
    collections::BTreeMap,
    ffi::OsString,
    fs, io,
    os::fd::OwnedFd,
    path::{Path, PathBuf},
    process::{Child, Stdio},
    sync::{Arc, mpsc},
    thread,
    time::{Duration, Instant},
};

use anyhow::Context as _;
use command_fds::{CommandFdExt as _, FdMapping};
use jarvis_contracts::TEXTS;
use jarvis_local::layout::Place;
use jarvis_system::{folder::Private, scope::launcher};
use rustix::{
    event::{PollFd, PollFlags, Timespec, poll},
    process::{Pid, PidfdFlags, pidfd_open},
};
use serde_json::{Map, Value, json};
use tokio::{
    io::{AsyncBufReadExt as _, AsyncWriteExt as _, BufReader},
    net::unix::pipe,
    sync::oneshot,
    task::spawn_blocking,
    time::{timeout, timeout_at},
};

use super::{
    scratch::Scratch,
    seccomp,
    shut::{SCRATCH, Shut, WORKSPACE},
    usrview::{Computer, UNREADABLE, View},
};
use crate::store::inside::Inside;

pub const BWRAP: &str = "/usr/bin/bwrap";
/// What this server puts there for one request.
const SHARED: &str = "/run/jarvis";
const STATE: &str = "/state";
const PROGRAM: &str = "/jarvis/bin/jarvis-engine";
const MEDIA: &str = "/opt/media";
/// The socket of the shared folder through which a command gets out.
pub const NETWORK: &str = "network.sock";
/// The folder of the shared one where what a command serves gets its socket. The engine makes it there, and
/// the request's tools open it.
pub const APPS: &str = "apps";
/// The engine's private folder in a profile.
const PRIVATE: &str = "engine";
/// Of one command.
const OPEN_FILES: u32 = 512;
/// The longest path of a socket, well below the 107 bytes that Linux takes.
const LONGEST: usize = 90;
/// The number under which the sandbox gets the folder for what is needed only for a while.
const TMP_FD: i32 = 3;
/// Said of a command when not all that the user shut can be kept from it.
const UNMASKED: &str = TEXTS.at("command").at("unmasked").words();

pub const BASH: &str = "/usr/bin/bash";
/// Runs before the sandbox and becomes it. It closes every open file above the number in `$1`: one of
/// this server's that was not made to end here would go along otherwise.
pub const CLOSES: &str = r#"last=$1; shift
for open in /proc/self/fd/*; do open=${open##*/}; [ "$open" -le "$last" ] || exec {open}>&-; done
exec -- "$@""#;

/// Git's defaults inside, and the sandbox's own loopback in place of this computer's hosts.
const GITCONFIG: &str = include_str!("../../../../contracts/sandbox/gitconfig");
const HOSTS: &str = include_str!("../../../../contracts/sandbox/hosts");

/// The engine with its commands, all together.
const SCOPE: [&str; 14] = [
    "/usr/bin/systemd-run",
    "--user",
    "--scope",
    "--quiet",
    "--collect",
    "--expand-environment=no",
    "-p",
    "MemoryMax=4G",
    "-p",
    "MemorySwapMax=0",
    "-p",
    "TasksMax=1024",
    "-p",
    "CPUWeight=20", // a game or a window of the user comes first
];
/// The part of all processors that one sandbox may use, in percent.
const PROCESSORS: usize = 75;
/// The network too: the way out of a command leads through this server.
pub const ISOLATED: [&str; 6] = [
    "--unshare-all",
    "--die-with-parent",
    "--new-session",
    "--clearenv",
    "--cap-drop",
    "ALL",
];
pub const TRUST: [&str; 2] = ["/etc/ssl", "/etc/ca-certificates"];

/// The start of a command that gets a group of its own, with limits for all its programs together.
pub fn scope() -> impl Iterator<Item = String> {
    let processors = thread::available_parallelism().map_or(1, usize::from);
    let quota = format!("CPUQuota={}%", processors * PROCESSORS);
    let limited = ["-p".to_owned(), quota, "--".to_owned()];
    SCOPE.into_iter().map(str::to_owned).chain(limited)
}

/// How long the engine may take to read a line, and to end once its input did.
const READ: Duration = Duration::from_secs(10);
const END: Duration = Duration::from_secs(2);
/// How long one that was killed is waited for: a disk that hangs can hold it for good.
const KILLED: Duration = Duration::from_secs(10);
/// How long what a request needs may take to be made. A look at this computer's programs, which others
/// may wait for too, takes up to a minute of it.
const PREPARES: Duration = Duration::from_secs(90);
/// An engine says that it is there every 10 seconds, whatever it does.
const SILENT: Duration = Duration::from_secs(60);
/// The longest line of the engine. A checkpoint may be 32 MiB.
const LONGEST_LINE: usize = 34 * 1024 * 1024;

/// What this computer lends to every sandbox.
pub struct Lent {
    pub engine: PathBuf,
    /// The Python package that opens pictures, for the user's own scripts.
    pub pillow: PathBuf,
    pub computer: Computer,
    pub view: View,
    pub scratch: Scratch,
}

/// One request's sandbox. What was written for it goes when this is dropped.
pub struct Prepared {
    pub command: Vec<OsString>,
    pub tmp: OwnedFd,
    pub shared: Private,
    /// What the user shut, as the engine takes it.
    pub shut: Value,
    /// What decides which files it sees. Two sandboxes with the same are as good as one.
    pub sees: Vec<OsString>,
    /// Without it not all that the user shut could be kept from a command.
    pub may_run: bool,
}

/// Does `work` on a thread that nobody else waits for, and gives it up after `limit`. What it came to
/// goes then once it is done.
async fn within<T: Send + 'static>(
    limit: Duration,
    work: impl FnOnce() -> anyhow::Result<T> + Send + 'static,
) -> anyhow::Result<T> {
    let made = timeout(limit, spawn_blocking(work)).await;
    made.context("it took too long")??
}

impl Lent {
    /// Makes what one request's engine reads. `deny` is the profile's own setting.
    pub async fn ready(
        self: &Arc<Self>,
        profile: PathBuf,
        workspace: PathBuf,
        deny: Vec<String>,
    ) -> anyhow::Result<Prepared> {
        let lent = self.clone();
        within(PREPARES, move || {
            let shut = Shut::new(&deny, &workspace)?;
            lent.prepare(&profile, &workspace, &shut)
        })
        .await
    }

    /// It looks through the whole workspace and perhaps through this computer's programs.
    fn prepare(&self, profile: &Path, workspace: &Path, shut: &Shut) -> anyhow::Result<Prepared> {
        let shared = shared()?;
        let filter = seccomp::program().context("no filter for this kind of computer")?;
        fs::write(shared.path().join("filter"), filter)?;
        let commands = commands_file(&self.computer.places(), |path| Path::new(path).exists());
        fs::write(shared.path().join("commands.json"), commands.to_string())?;
        fs::write(shared.path().join("gitconfig"), GITCONFIG)?;
        fs::write(shared.path().join("hosts"), HOSTS)?;
        fs::create_dir(shared.path().join(APPS))?;
        Inside::root(profile)?.folder(PRIVATE)?;
        let tmp = self.scratch.open(workspace)?;
        let masks = shut.masks(workspace)?;
        let folders = Folders {
            state: &profile.join(PRIVATE),
            workspace,
            shared: shared.path(),
        };
        Ok(Prepared {
            sees: masks.options.clone(),
            command: self.command(&folders, masks.options),
            tmp,
            shared,
            shut: shut.told(),
            may_run: masks.is_all,
        })
    }

    /// The command that starts the engine in its own scope and sandbox.
    fn command(&self, folders: &Folders<'_>, masks: Vec<OsString>) -> Vec<OsString> {
        let mut line = Line::default();
        line.add(scope()).add([BWRAP]).add(ISOLATED);
        line.add(["--ro-bind", "/usr", "/usr"]);
        line.add(self.computer.places().iter().flat_map(Place::options));
        line.add(self.view.of(&self.computer).iter());
        line.add(["--hostname", "jarvis-profile"]);
        line.mount("--ro-bind", &self.engine, PROGRAM);
        line.mount("--ro-bind", &self.pillow, &format!("{MEDIA}/PIL"));
        let beside = self.pillow.with_file_name("pillow.libs");
        line.mount("--ro-bind-try", &beside, &format!("{MEDIA}/pillow.libs"));
        for path in TRUST {
            line.add(["--ro-bind-try", path, path]);
        }
        for name in ["gitconfig", "hosts"] {
            let from = folders.shared.join(name);
            line.mount("--ro-bind", &from, &format!("/etc/{name}"));
        }
        line.add(["--proc", "/proc", "--dev", "/dev"]);
        // By its handle: a link put at its name by now is not what is mounted.
        line.add(["--bind-fd", &TMP_FD.to_string(), SCRATCH]);
        line.add(["--tmpfs", "/run"]);
        line.mount("--ro-bind", folders.shared, SHARED);
        let apps = folders.shared.join(APPS);
        line.mount("--bind", &apps, &format!("{SHARED}/{APPS}"));
        line.mount("--bind", folders.state, STATE);
        line.mount("--bind", folders.workspace, WORKSPACE);
        line.add(masks);
        line.add(["--chdir", WORKSPACE]);
        for (name, value) in [
            ("PATH", "/usr/bin"),
            ("HOME", STATE),
            ("TMPDIR", SCRATCH),
            ("LANG", "C.UTF-8"),
        ] {
            line.add(["--setenv", name, value]);
        }
        line.add([PROGRAM, "--folder", WORKSPACE, "--state", STATE]);
        line.add(["--commands", &format!("{SHARED}/commands.json")]);
        line.0
    }
}

struct Folders<'a> {
    state: &'a Path,
    workspace: &'a Path,
    shared: &'a Path,
}

/// The words of a command.
#[derive(Default)]
pub struct Line(pub Vec<OsString>);

impl Line {
    pub fn add(&mut self, words: impl IntoIterator<Item = impl Into<OsString>>) -> &mut Self {
        self.0.extend(words.into_iter().map(Into::into));
        self
    }

    pub fn mount(&mut self, how: &str, from: &Path, to: &str) {
        self.add([how.as_ref(), from.as_os_str(), to.as_ref()]);
    }
}

/// A folder with a path short enough for a socket in it.
fn shared() -> io::Result<Private> {
    const PREFIX: &str = "jv-eg-";
    let runtime = std::env::var_os("XDG_RUNTIME_DIR").filter(|it| !it.is_empty());
    let short = |it: &Private| it.path().join(NETWORK).as_os_str().len() <= LONGEST;
    let made = runtime.and_then(|it| Private::new(Path::new(&it), PREFIX).ok());
    match made.filter(short) {
        Some(made) => Ok(made),
        None => Private::new(&std::env::temp_dir(), PREFIX),
    }
}

/// The environment of a command that keeps what it caches in `home`.
fn environment(home: &str) -> [(&'static str, String); 15] {
    [
        ("PYTHONPATH", MEDIA.into()),
        ("PATH", "/usr/bin".into()),
        ("HOME", home.into()),
        ("GIT_CONFIG_GLOBAL", format!("{WORKSPACE}/.gitconfig")),
        ("LANG", "C.UTF-8".into()),
        ("TMPDIR", SCRATCH.into()),
        ("TERM", "dumb".into()),
        ("CI", "1".into()),
        ("GIT_TERMINAL_PROMPT", "0".into()),
        // Node's own `fetch` and `http` ignore the proxy without it.
        ("NODE_USE_ENV_PROXY", "1".into()),
        ("DOTNET_CLI_HOME", home.into()),
        ("DOTNET_CLI_TELEMETRY_OPTOUT", "1".into()),
        ("DOTNET_SKIP_FIRST_TIME_EXPERIENCE", "1".into()),
        ("DOTNET_NOLOGO", "1".into()),
        ("MSBUILDDISABLENODEREUSE", "1".into()),
    ]
}

/// What a command may see, in the format of `jarvis-engine --commands`.
fn commands_file(places: &[Place], is_there: impl Fn(&str) -> bool) -> Value {
    let same = |path: &str| json!({"from": path, "to": path});
    let mut mounts = vec![same("/usr"), same(MEDIA)];
    mounts.extend(TRUST.map(|path| json!({"from": path, "to": path, "optional": true})));
    mounts.extend(["/etc/gitconfig", "/etc/hosts"].map(same));
    let mut links = BTreeMap::new();
    for place in places {
        match place {
            Place::Link { at, to } => drop(links.insert(at, to)),
            Place::Folder(at) => mounts.push(json!({"from": at, "to": at})),
        }
    }
    mounts.push(json!({"from": SCRATCH, "to": SCRATCH, "write": true}));
    let hidden = UNREADABLE.map(|name| format!("/proc/{name}"));
    let named = |variables: Vec<(&str, String)>| -> Map<String, Value> {
        let all = variables.into_iter();
        all.map(|(name, value)| (name.to_owned(), value.into()))
            .collect()
    };
    // Kept to one folder, a command has its caches in its own /tmp.
    let everywhere = environment(WORKSPACE);
    let mut alone = environment(SCRATCH).to_vec();
    alone.retain(|it| !everywhere.contains(it));
    json!({
        "mounts": mounts,
        "links": links,
        "unreadable": hidden.iter().filter(|it| is_there(it)).collect::<Vec<_>>(),
        "environment": named(everywhere.to_vec()),
        "one_folder": named(alone),
        "filter": format!("{SHARED}/filter"),
        "open_files": OPEN_FILES,
        "network": format!("{SHARED}/{NETWORK}"),
        "apps": format!("{SHARED}/{APPS}"),
    })
}

/// A running engine, or its tools. Dropped, it is killed, and by its sandbox all that it started.
pub struct Engine {
    pub input: Input,
    pub output: Lines,
    pub keeper: Keeper,
    /// Its first program, by whose group its work is counted.
    pub pid: u32,
}

/// Where a program reads. It takes no more once a line was not written whole: the next one would be read
/// as the rest of that.
pub struct Input(Option<pipe::Sender>);

/// The lines that a program writes.
pub struct Lines {
    from: BufReader<pipe::Receiver>,
    /// The start of a line.
    begun: Vec<u8>,
    longest: usize,
    /// How long it may say nothing, if there is a limit, and since when it did.
    silent: Option<Duration>,
    heard: Instant,
    ends: Option<Instant>,
}

/// Why nothing more is read. The program is to be ended then.
#[derive(Debug, PartialEq, Eq)]
pub enum Cut {
    /// It said nothing for too long: it hangs, or was stopped.
    Silent,
    /// The time that it had is over.
    Late,
    TooLong,
    Lost,
}

/// Has a program run on. Dropped, it kills it.
pub struct Keeper {
    orders: mpsc::Sender<Duration>,
    ended: oneshot::Receiver<()>,
}

impl Prepared {
    /// Why no command may run in this request, if so. The answer to every check of one.
    #[must_use]
    pub fn no_command(&self) -> Option<&'static str> {
        (!self.may_run).then_some(UNMASKED)
    }

    /// Starts the engine. Its log lines go to `said`.
    pub async fn start(&self, said: OwnedFd) -> io::Result<Engine> {
        let mut engine = start(&self.command, Some(self.tmp.try_clone()?), said).await?;
        engine.output.silent = Some(SILENT);
        Ok(engine)
    }
}

/// Starts a program with what `systemd-run` needs of this server's environment and none of its open
/// files but `given`, which is its number `TMP_FD`.
pub async fn start(
    command: &[OsString],
    given: Option<OwnedFd>,
    said: OwnedFd,
) -> io::Result<Engine> {
    fs::metadata(command.first().ok_or(io::ErrorKind::NotFound)?)?;
    let last = if given.is_some() { TMP_FD } else { 2 };
    let given = given.map(|parent_fd| FdMapping {
        parent_fd,
        child_fd: TMP_FD,
    });
    let mut launcher = launcher(BASH);
    launcher
        .args(["-c", CLOSES, "jarvis", &last.to_string()])
        .args(command)
        .fd_mappings(given.into_iter().collect())
        .map_err(io::Error::other)?
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(said);
    let (keeper, orders) = mpsc::channel();
    let (began, begins) = oneshot::channel();
    let (ends, ended) = oneshot::channel();
    // A sandbox dies with the thread that started it (`bwrap --die-with-parent`), so one thread
    // starts it and stays until it has ended. A runtime's own thread might not.
    let thread = thread::Builder::new().name("jarvis-engine".into());
    thread.spawn(move || {
        let started = launcher.spawn();
        drop(launcher); // and with it this side's copies of what it was given
        let mut child = match started {
            Ok(child) => child,
            Err(error) => return drop(began.send(Err(error))),
        };
        let pipes = (child.stdin.take(), child.stdout.take(), child.id());
        let _ = began.send(Ok(pipes));
        if let Ok(patience) = orders.recv() {
            wait(&child, patience);
        }
        let _ = child.kill();
        let _ = child.wait();
        let _ = ends.send(());
    })?;
    let gone = || io::Error::other("the engine's thread ended");
    let (input, output, pid) = begins.await.map_err(|_| gone())??;
    let (input, output) = input.zip(output).ok_or_else(gone)?;
    Ok(Engine {
        pid,
        input: Input(Some(pipe::Sender::from_owned_fd(input.into())?)),
        output: Lines {
            from: BufReader::new(pipe::Receiver::from_owned_fd(output.into())?),
            begun: Vec::new(),
            longest: LONGEST_LINE,
            silent: None,
            heard: Instant::now(),
            ends: None,
        },
        keeper: Keeper {
            orders: keeper,
            ended,
        },
    })
}

/// Waits for a program to end, for as long as `limit`.
pub fn wait(child: &Child, limit: Duration) {
    let pid = i32::try_from(child.id()).ok().and_then(Pid::from_raw);
    let handle = pid.and_then(|pid| pidfd_open(pid, PidfdFlags::empty()).ok());
    if let (Some(handle), Ok(limit)) = (handle, Timespec::try_from(limit)) {
        let _ = poll(&mut [PollFd::new(&handle, PollFlags::IN)], Some(&limit));
    }
}

impl Engine {
    /// Ends its input, and it with it: by force when it takes too long. False when it was not seen to
    /// end.
    pub async fn end(self) -> bool {
        drop((self.input, self.output));
        self.keeper.end(END).await
    }
}

impl Input {
    /// Sends a line. An error: it is gone, or does not read, and then it is to be ended.
    pub async fn write(&mut self, line: &[u8]) -> io::Result<()> {
        self.write_within(line, READ).await
    }

    async fn write_within(&mut self, line: &[u8], limit: Duration) -> io::Result<()> {
        // It is back in its place only after a whole line, also when nobody waits for this any more.
        let mut input = self.0.take().ok_or(io::ErrorKind::BrokenPipe)?;
        timeout(limit, input.write_all(line)).await??;
        self.0 = Some(input);
        Ok(())
    }
}

impl Lines {
    /// Whether it may say nothing for as long as it likes: nothing is asked of it.
    pub fn may_be_silent(&mut self, may: bool) {
        self.silent = (!may).then_some(SILENT);
        self.heard = Instant::now();
        self.ends = None;
    }

    /// Reads no line longer than this.
    pub fn no_longer(&mut self, than: usize) {
        self.longest = than;
    }

    /// Reads nothing after `at`: when the request has had its time, or a moment after it was stopped.
    pub fn until(&mut self, at: Instant) {
        self.ends = Some(at);
    }

    /// The next line with its end, or `None` when there are no more. Nothing is lost when it is given
    /// up and asked again. What comes after the last end of a line is not one.
    pub async fn next(&mut self) -> Result<Option<Vec<u8>>, Cut> {
        loop {
            if self.ends.is_some_and(|ends| ends <= Instant::now()) {
                return Err(Cut::Late);
            }
            let silent = self.silent.map(|silent| self.heard + silent);
            let more = self.from.fill_buf();
            let more = match silent.into_iter().chain(self.ends).min() {
                Some(first) => match timeout_at(first.into(), more).await {
                    Ok(more) => more,
                    Err(_) if self.ends == Some(first) => return Err(Cut::Late),
                    Err(_) => return Err(Cut::Silent),
                },
                None => more.await,
            };
            let more = more.map_err(|_| Cut::Lost)?;
            if more.is_empty() {
                return Ok(None);
            }
            self.heard = Instant::now();
            let end = more.iter().position(|byte| *byte == b'\n');
            let size = end.map_or(more.len(), |end| end + 1);
            if self.begun.len() + size > self.longest {
                return Err(Cut::TooLong);
            }
            self.begun.extend_from_slice(&more[..size]);
            self.from.consume(size);
            if end.is_some() {
                return Ok(Some(std::mem::take(&mut self.begun)));
            }
        }
    }
}

impl Keeper {
    /// Returns once the program has ended: by force when that takes longer than `patience`. False when
    /// it was not seen to end even so. Its thread then goes on waiting for it.
    pub async fn end(self, patience: Duration) -> bool {
        self.end_within(patience, KILLED).await
    }

    async fn end_within(self, patience: Duration, killed: Duration) -> bool {
        let _ = self.orders.send(patience);
        timeout(patience + killed, self.ended).await.is_ok()
    }
}

#[cfg(test)]
pub mod tests {
    use std::os::{fd::AsRawFd as _, unix::fs::symlink};

    use jarvis_system::names::text;
    use rustix::fs::{Mode, OFlags};

    use super::{super::usrview::lay_places, *};

    /// What `{quota}` stands for in the cases: three quarters of this computer's processors.
    pub fn quota() -> String {
        let all = thread::available_parallelism().map_or(1, usize::from);
        format!("CPUQuota={}%", all * 75)
    }

    const CASES: &str = include_str!("../../../../contracts/cases/web_engine.json");

    fn lent(root: &Path) -> Lent {
        Lent {
            engine: "/engine".into(),
            pillow: "/packages/PIL".into(),
            computer: Computer {
                usr: root.join("usr"),
                records: root.join("records"),
                extra: vec![],
                rea: None,
            },
            view: View::default(),
            scratch: Scratch::default(),
        }
    }

    fn place() -> io::Result<Private> {
        Private::new(&std::env::temp_dir(), "jarvis-web-")
    }

    #[test]
    fn a_sandbox_holds_what_pythons_does() -> anyhow::Result<()> {
        let cases: Value = serde_json::from_str(CASES)?;
        let folders = Folders {
            state: Path::new("/profile/engine"),
            workspace: Path::new("/files"),
            shared: Path::new("/shared"),
        };
        // The case is of a system with one folder of libraries. Others differ from it in one link.
        for lib64 in ["usr/lib", "usr/lib64"] {
            let mut case = cases["sandbox"].clone();
            let command = case["command"].as_array_mut().context("no command")?;
            let at = command.iter().position(|it| it == "/lib64");
            command[at.context("no /lib64")? - 1] = lib64.into();
            case["commands"]["links"]["/lib64"] = lib64.into();

            let place = place()?;
            lay_places(place.path(), lib64)?;
            let lent = lent(place.path());
            let command = lent.command(&folders, vec!["{masks}".into()]);
            let usr = place.path().join("usr");
            let command: Vec<_> = command
                .iter()
                .map(|it| text(it).replace(&*text(usr.as_os_str()), "/usr"))
                .map(|it| it.replace(&quota(), "{quota}"))
                .collect();
            assert_eq!(json!(command), case["command"]);
            let commands = commands_file(&lent.computer.places(), |_| true);
            assert_eq!(commands, case["commands"]);
        }
        Ok(())
    }

    #[test]
    fn what_is_written_for_a_request_goes_with_it() -> anyhow::Result<()> {
        let place = place()?;
        let (profile, workspace) = (place.path().join("profile"), place.path().join("files"));
        fs::create_dir(&profile)?;
        fs::create_dir(&workspace)?;
        fs::write(workspace.join("a.key"), "")?;
        let shut = Shut::new(&["*.key".into()], &workspace)?;
        let ready = lent(place.path()).prepare(&profile, &workspace, &shut)?;
        assert_eq!(ready.no_command(), None);
        assert_eq!(ready.shut, json!({"names": ["*.key"], "paths": []}));
        let shared = ready.shared.path().to_owned();
        let commands: Value = serde_json::from_slice(&fs::read(shared.join("commands.json"))?)?;
        assert!(
            !commands
                .to_string()
                .contains(&*text(place.path().as_os_str()))
        );
        // `seccomp.rs` holds the filter itself to what it must refuse.
        let filter = seccomp::program().context("no filter")?;
        assert_eq!(fs::read(shared.join("filter"))?, filter);
        assert!(profile.join("engine").is_dir());
        assert!(workspace.join(super::super::shut::TMP).is_dir());
        assert!(ready.command.contains(&"/workspace/a.key".into()));
        drop(ready);
        assert!(!shared.exists());
        // A link in place of the engine's folder is refused.
        fs::remove_dir(profile.join("engine"))?;
        symlink(place.path(), profile.join("engine"))?;
        let refused = lent(place.path()).prepare(&profile, &workspace, &shut);
        assert!(refused.is_err());
        Ok(())
    }

    #[tokio::test]
    async fn no_command_may_run_when_more_is_shut_than_can_be_masked() -> anyhow::Result<()> {
        let place = place()?;
        let (profile, workspace) = (place.path().join("profile"), place.path().join("files"));
        fs::create_dir(&profile)?;
        fs::create_dir(&workspace)?;
        for number in 0..=500 {
            fs::write(workspace.join(format!("{number}.key")), "")?;
        }
        let lent = Arc::new(lent(place.path()));
        let ready = lent.ready(profile, workspace, vec!["*.key".into()]).await?;
        assert_eq!(ready.no_command(), Some(UNMASKED));
        assert!(UNMASKED.starts_with("Not run: "));
        Ok(())
    }

    #[tokio::test]
    async fn what_takes_too_long_to_make_is_given_up() {
        let began = Instant::now();
        let slow = || {
            thread::sleep(Duration::from_millis(800));
            Ok(())
        };
        assert!(within(Duration::from_millis(50), slow).await.is_err());
        assert!(began.elapsed() < Duration::from_millis(700));
        assert!(within(PREPARES, || Ok(())).await.is_ok());
    }

    /// With a script in place of the engine, in the real sandbox of this computer.
    #[tokio::test]
    #[ignore = "run by hand: it needs bwrap and the user's service manager"]
    async fn the_real_sandbox_starts() -> anyhow::Result<()> {
        use std::os::unix::fs::PermissionsExt as _;
        const SCRIPT: &str = "#!/usr/bin/bash
            read -r word; echo $word $PWD $HOME $TMPDIR
            echo $(ls /workspace /state /run/jarvis /opt/media)
            git config user.name; cat /etc/hosts | head -1
            echo made > /tmp/made; ls /proc/$$/fd > /tmp/open; echo $(cat /tmp/open)
            (exec 9<>/dev/tcp/127.0.0.1/22) 2>/dev/null || echo no network
            cat /workspace/a.key; ls /home || echo no home";
        let place = place()?;
        let (profile, workspace) = (place.path().join("profile"), place.path().join("files"));
        for folder in [&profile, &workspace, &place.path().join("PIL")] {
            fs::create_dir(folder)?;
        }
        fs::write(workspace.join("a.key"), "a secret")?;
        let engine = place.path().join("engine");
        fs::write(&engine, SCRIPT)?;
        fs::set_permissions(&engine, fs::Permissions::from_mode(0o755))?;
        let lent = Lent {
            engine,
            pillow: place.path().join("PIL"),
            computer: Computer {
                usr: "/usr".into(),
                records: "/var/lib/pacman/local".into(),
                extra: vec![],
                rea: None,
            },
            ..lent(place.path())
        };
        let shut = Shut::new(&["*.key".into()], &workspace)?;
        let ready = lent.prepare(&profile, &workspace, &shut)?;
        let mut engine = ready.start(fs::File::open("/dev/null")?.into()).await?;
        engine.input.write(b"hello\n").await?;
        let told = all(&mut engine.output).await;
        assert_eq!(told[0], "hello /workspace /state /tmp");
        assert_eq!(
            told[1],
            "/opt/media: PIL /run/jarvis: commands.json filter gitconfig hosts /state: /workspace: a.key"
        );
        assert_eq!(
            told[2..],
            [
                "Jarvis Web",
                "127.0.0.1 localhost",
                "0 1 2 255",
                "no network",
                "no home"
            ]
        );
        assert_eq!(fs::read_to_string(workspace.join(".tmp/made"))?, "made\n");
        assert!(engine.end().await);
        Ok(())
    }

    async fn shell(script: &str) -> io::Result<Engine> {
        let command = ["/bin/sh", "-c", script].map(Into::into);
        start(&command, None, fs::File::open("/dev/null")?.into()).await
    }

    /// The next line without its end.
    async fn line(of: &mut Lines) -> String {
        let line = of.next().await.unwrap().unwrap();
        String::from_utf8(line).unwrap().trim_end().to_owned()
    }

    async fn all(of: &mut Lines) -> Vec<String> {
        let mut all = Vec::new();
        while let Ok(Some(line)) = of.next().await {
            all.push(String::from_utf8(line).unwrap().trim_end().to_owned());
        }
        all
    }

    #[tokio::test]
    async fn a_program_gets_no_open_file_and_little_of_the_environment() -> io::Result<()> {
        // One that nobody made to end with this program, as one from another library could be.
        let open = rustix::fs::open("/dev/null", OFlags::RDONLY, Mode::empty())?;
        assert!(open.as_raw_fd() > TMP_FD);
        const LISTS: &str = "for open in /proc/$$/fd/*; do [ -e $open ] && echo ${open##*/}; done";
        let mut engine = shell(LISTS).await?;
        assert_eq!(all(&mut engine.output).await, ["0", "1", "2"]);
        // What it is given is there, whatever has its number here.
        let command = ["/bin/sh", "-c", LISTS].map(Into::into);
        let given = fs::File::open("/dev/null")?.into();
        let said = fs::File::open("/dev/null")?.into();
        let mut engine = start(&command, Some(given), said).await?;
        assert_eq!(all(&mut engine.output).await, ["0", "1", "2", "3"]);

        const TOLD: [&str; 3] = ["PATH", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"];
        const SHELLS: [&str; 4] = ["PWD", "OLDPWD", "SHLVL", "_"];
        let mut engine = shell("env").await?;
        let told = all(&mut engine.output).await;
        assert!(told.iter().any(|line| line.starts_with("PATH=")));
        for line in told {
            let name = line.split('=').next().unwrap_or_default();
            assert!(TOLD.contains(&name) || SHELLS.contains(&name), "{name}");
        }
        assert!(std::env::vars_os().any(|(name, _)| !TOLD.iter().any(|told| name == *told)));
        Ok(())
    }

    #[tokio::test]
    async fn an_engine_is_told_and_read_and_ends_with_its_input() -> io::Result<()> {
        let mut engine = shell("read -r line; echo \"told $line\"; cat").await?;
        engine.input.write(b"it\n").await?;
        assert_eq!(line(&mut engine.output).await, "told it");
        let began = Instant::now();
        assert!(engine.end().await);
        assert!(began.elapsed() < END);
        Ok(())
    }

    #[tokio::test]
    async fn an_engine_that_does_not_end_is_killed() -> io::Result<()> {
        let mut engine = shell("echo $$; exec sleep 60").await?;
        let process = Path::new("/proc").join(line(&mut engine.output).await);
        assert!(process.exists());
        let Engine { input, keeper, .. } = engine;
        assert!(keeper.end(Duration::from_millis(50)).await);
        assert!(!process.exists());
        drop(input);
        // And one that nobody holds any more, at once.
        let Engine {
            mut output,
            input,
            keeper: Keeper { orders, ended },
            ..
        } = shell("exec sleep 60").await?;
        drop(orders);
        let ended = timeout(Duration::from_secs(15), ended).await;
        assert!(ended.is_ok_and(|ended| ended.is_ok()));
        assert_eq!(output.next().await, Ok(None));
        drop(input);
        // And one that nothing ends, as when a disk hangs, is not waited for without end.
        let (orders, _held) = mpsc::channel();
        let (_never, ended) = oneshot::channel();
        let keeper = Keeper { orders, ended };
        let moment = Duration::from_millis(20);
        assert!(!keeper.end_within(moment, moment).await);
        Ok(())
    }

    #[tokio::test]
    async fn an_engine_that_was_stopped_is_noticed_and_ended() -> io::Result<()> {
        let mut engine = shell("echo $$; kill -STOP $$; echo never").await?;
        let process = Path::new("/proc").join(line(&mut engine.output).await);
        engine.output.silent = Some(Duration::from_millis(300));
        assert_eq!(engine.output.next().await, Err(Cut::Silent));
        assert!(process.exists());
        assert!(engine.end().await);
        assert!(!process.exists());
        Ok(())
    }

    #[tokio::test]
    async fn an_engine_has_its_limits_from_the_start() -> anyhow::Result<()> {
        let shared = place()?;
        let prepared = Prepared {
            command: ["/bin/sh", "-c", "exec cat"].map(Into::into).into(),
            tmp: fs::File::open(shared.path())?.into(),
            shared,
            shut: Value::Null,
            sees: Vec::new(),
            may_run: true,
        };
        let engine = prepared.start(fs::File::open("/dev/null")?.into()).await?;
        assert_eq!(engine.output.silent, Some(SILENT));
        assert_eq!(engine.output.longest, LONGEST_LINE);
        assert!(engine.end().await);
        Ok(())
    }

    #[tokio::test]
    async fn a_line_has_a_longest_length_and_a_request_its_time() -> io::Result<()> {
        let mut engine = shell("echo 1234; echo 12345; exec sleep 60").await?;
        engine.output.no_longer(5);
        assert_eq!(line(&mut engine.output).await, "1234");
        assert_eq!(engine.output.next().await, Err(Cut::TooLong));

        // Also when there is more to read.
        let mut engine = shell("printf 'a\\nb\\n'; exec sleep 60").await?;
        assert_eq!(line(&mut engine.output).await, "a");
        assert!(!engine.output.from.fill_buf().await?.is_empty());
        engine.output.until(Instant::now());
        assert_eq!(engine.output.next().await, Err(Cut::Late));

        // One that says nothing, and one that never stops saying something.
        for script in ["exec sleep 60", "while :; do echo again; done"] {
            let mut engine = shell(script).await?;
            let began = Instant::now();
            engine.output.until(began + Duration::from_millis(200));
            let ends = loop {
                match engine.output.next().await {
                    Ok(Some(_)) => {}
                    ends => break ends,
                }
            };
            assert_eq!(ends, Err(Cut::Late), "{script}");
            assert!(began.elapsed() < Duration::from_secs(10));
        }
        Ok(())
    }

    #[tokio::test]
    async fn a_line_that_was_begun_is_read_on_when_it_is_asked_again() -> io::Result<()> {
        let mut engine = shell("printf be; read -r go; echo gun; printf cut").await?;
        let first = timeout(Duration::from_millis(300), engine.output.next()).await;
        assert!(first.is_err());
        engine.input.write(b"go\n").await?;
        assert_eq!(line(&mut engine.output).await, "begun");
        // What a crash cut off is no line.
        assert_eq!(engine.output.next().await, Ok(None));
        Ok(())
    }

    #[tokio::test]
    async fn after_a_line_that_was_not_written_whole_nothing_more_is() -> io::Result<()> {
        let mut engine = shell("exec sleep 60").await?;
        let long = vec![b'x'; 1 << 20];
        let began = Instant::now();
        let limit = Duration::from_millis(200);
        let written = engine.input.write_within(&long, limit).await;
        assert_eq!(
            written.map_err(|error| error.kind()),
            Err(io::ErrorKind::TimedOut)
        );
        assert!(began.elapsed() < Duration::from_secs(8));
        let next = engine.input.write(b"next\n").await;
        assert_eq!(
            next.map_err(|error| error.kind()),
            Err(io::ErrorKind::BrokenPipe)
        );

        // The same when nobody waited for the end of the line.
        let mut engine = shell("exec sleep 60").await?;
        assert!(timeout(limit, engine.input.write(&long)).await.is_err());
        assert!(engine.input.write(b"next\n").await.is_err());
        Ok(())
    }

    #[tokio::test]
    async fn an_engine_that_is_not_there_is_an_error() -> io::Result<()> {
        let said = fs::File::open("/dev/null")?.into();
        assert!(start(&["/none".into()], None, said).await.is_err());
        Ok(())
    }
}
