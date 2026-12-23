//! The sandbox the engine works in for one request, and that of its commands.
//! `webchat/engine_sandbox.py` in Rust.
//!
//! The engine sees the programs of the web chat, the profile's workspace and a private folder of
//! its own. It has no network and nothing else of the profile. Its commands run in a second
//! sandbox, which it builds itself from the file written here (ADR 0071): they see the workspace
//! and none of the engine's private files, sockets or processes.

use std::{
    ffi::OsString,
    fs, io,
    os::fd::OwnedFd,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::mpsc,
    thread,
    time::Duration,
};

use anyhow::Context as _;
use command_fds::{CommandFdExt as _, FdMapping};
use jarvis_system::folder::Private;
use rustix::{
    event::{PollFd, PollFlags, Timespec, poll},
    process::{Pid, PidfdFlags, pidfd_open},
};
use serde_json::{Map, Value, json};
use tokio::{io::AsyncWriteExt as _, net::unix::pipe, sync::oneshot, time::timeout};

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
/// The engine's private folder in a profile.
const PRIVATE: &str = "engine";
/// Of one command.
const OPEN_FILES: u32 = 512;
/// The longest path of a socket, well below the 107 bytes that Linux takes.
const LONGEST: usize = 90;
/// The number under which the sandbox gets the folder for what is needed only for a while.
const TMP_FD: i32 = 3;

/// Git's defaults inside, and the sandbox's own loopback in place of this computer's hosts.
const GITCONFIG: &str = include_str!("../../../../contracts/sandbox/gitconfig");
const HOSTS: &str = include_str!("../../../../contracts/sandbox/hosts");

/// The engine with its commands, all together.
pub const SCOPE: [&str; 13] = [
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
    "--",
];
/// The network too: the way out of a command leads through this server.
pub const ISOLATED: [&str; 6] = [
    "--unshare-all",
    "--die-with-parent",
    "--new-session",
    "--clearenv",
    "--cap-drop",
    "ALL",
];
pub const LINKS: [(&str, &str); 3] = [
    ("/bin", "usr/bin"),
    ("/lib", "usr/lib"),
    ("/lib64", "usr/lib"),
];
pub const TRUST: [&str; 2] = ["/etc/ssl", "/etc/ca-certificates"];

/// How long the engine may take to read a line, and to end once its input did.
const READ: Duration = Duration::from_secs(10);
const END: Duration = Duration::from_secs(2);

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
    command: Vec<OsString>,
    tmp: OwnedFd,
    pub shared: Private,
    /// Without it not all that the user shut could be kept from a command, so none may run.
    pub may_run: bool,
}

impl Lent {
    /// Writes what one request's engine reads. It looks through the whole workspace, so it is no
    /// work for a thread that others wait for.
    pub fn prepare(
        &self,
        profile: &Path,
        workspace: &Path,
        shut: &Shut,
    ) -> anyhow::Result<Prepared> {
        let shared = shared()?;
        let filter = seccomp::program().context("no filter for this kind of computer")?;
        fs::write(shared.path().join("filter"), filter)?;
        let commands = commands_file(|path| Path::new(path).exists());
        fs::write(shared.path().join("commands.json"), commands.to_string())?;
        fs::write(shared.path().join("gitconfig"), GITCONFIG)?;
        fs::write(shared.path().join("hosts"), HOSTS)?;
        Inside::root(profile)?.folder(PRIVATE)?;
        let tmp = self.scratch.open(workspace)?;
        let masks = shut.masks(workspace)?;
        let folders = Folders {
            state: &profile.join(PRIVATE),
            workspace,
            shared: shared.path(),
        };
        Ok(Prepared {
            command: self.command(&folders, masks.options),
            tmp,
            shared,
            may_run: masks.is_all,
        })
    }

    /// The command that starts the engine in its own scope and sandbox.
    fn command(&self, folders: &Folders<'_>, masks: Vec<OsString>) -> Vec<OsString> {
        let mut line = Line::default();
        line.add(SCOPE).add([BWRAP]).add(ISOLATED);
        line.add(["--ro-bind", "/usr", "/usr"]);
        for (place, target) in LINKS {
            line.add(["--symlink", target, place]);
        }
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
fn commands_file(is_there: impl Fn(&str) -> bool) -> Value {
    let same = |path: &str| json!({"from": path, "to": path});
    let mut mounts = vec![same("/usr"), same(MEDIA)];
    mounts.extend(TRUST.map(|path| json!({"from": path, "to": path, "optional": true})));
    mounts.extend(["/etc/gitconfig", "/etc/hosts"].map(same));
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
        "links": LINKS.into_iter().collect::<std::collections::BTreeMap<_, _>>(),
        "unreadable": hidden.iter().filter(|it| is_there(it)).collect::<Vec<_>>(),
        "environment": named(everywhere.to_vec()),
        "one_folder": named(alone),
        "filter": format!("{SHARED}/filter"),
        "open_files": OPEN_FILES,
        "network": format!("{SHARED}/{NETWORK}"),
    })
}

/// A running engine, or its tools. Dropped, it is killed, and by its sandbox all that it started.
pub struct Engine {
    pub input: pipe::Sender,
    pub output: pipe::Receiver,
    pub keeper: Keeper,
}

/// Has a program run on. Dropped, it kills it.
pub struct Keeper {
    orders: mpsc::Sender<Duration>,
    ended: oneshot::Receiver<()>,
}

impl Prepared {
    /// Starts the engine. Its log lines go to `said`.
    pub async fn start(&self, said: OwnedFd) -> io::Result<Engine> {
        let (program, words) = self.command.split_first().ok_or(io::ErrorKind::NotFound)?;
        let tmp = FdMapping {
            parent_fd: self.tmp.try_clone()?,
            child_fd: TMP_FD,
        };
        let mut command = Command::new(program);
        command
            .args(words)
            .fd_mappings(vec![tmp])
            .map_err(io::Error::other)?;
        start(command, said).await
    }
}

pub async fn start(mut command: Command, said: OwnedFd) -> io::Result<Engine> {
    command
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
        let started = command.spawn();
        drop(command); // and with it this side's copies of what it was given
        let mut child = match started {
            Ok(child) => child,
            Err(error) => return drop(began.send(Err(error))),
        };
        let pipes = (child.stdin.take(), child.stdout.take());
        let _ = began.send(Ok(pipes));
        if let Ok(patience) = orders.recv() {
            wait(&child, patience);
        }
        let _ = child.kill();
        let _ = child.wait();
        let _ = ends.send(());
    })?;
    let gone = || io::Error::other("the engine's thread ended");
    let (input, output) = begins.await.map_err(|_| gone())??;
    let (input, output) = input.zip(output).ok_or_else(gone)?;
    Ok(Engine {
        input: pipe::Sender::from_owned_fd(input.into())?,
        output: pipe::Receiver::from_owned_fd(output.into())?,
        keeper: Keeper {
            orders: keeper,
            ended,
        },
    })
}

/// Waits for a program to end, for as long as `limit`.
fn wait(child: &Child, limit: Duration) {
    let pid = i32::try_from(child.id()).ok().and_then(Pid::from_raw);
    let handle = pid.and_then(|pid| pidfd_open(pid, PidfdFlags::empty()).ok());
    if let (Some(handle), Ok(limit)) = (handle, Timespec::try_from(limit)) {
        let _ = poll(&mut [PollFd::new(&handle, PollFlags::IN)], Some(&limit));
    }
}

impl Engine {
    /// Sends a line. An error: it is gone, or does not read, and then it is to be ended.
    pub async fn write(&mut self, line: &[u8]) -> io::Result<()> {
        timeout(READ, self.input.write_all(line)).await?
    }

    /// Ends its input, and it with it: by force when it takes too long.
    pub async fn end(self) {
        self.end_within(END).await;
    }

    async fn end_within(self, patience: Duration) {
        drop((self.input, self.output));
        self.keeper.end(patience).await;
    }
}

impl Keeper {
    /// Returns once the program has ended: by force when that takes longer than `patience`.
    pub async fn end(self, patience: Duration) {
        let _ = self.orders.send(patience);
        let _ = self.ended.await;
    }
}

#[cfg(test)]
mod tests {
    use std::{os::unix::fs::symlink, time::Instant};

    use jarvis_system::names::text;
    use tokio::io::{AsyncBufReadExt as _, AsyncReadExt as _, BufReader};

    use super::*;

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

    /// `tests/test_webchat_engine_cases.py` holds Python to the same.
    #[test]
    fn a_sandbox_holds_what_pythons_does() -> anyhow::Result<()> {
        let place = place()?;
        let cases: Value = serde_json::from_str(CASES)?;
        let case = &cases["sandbox"];
        let folders = Folders {
            state: Path::new("/profile/engine"),
            workspace: Path::new("/files"),
            shared: Path::new("/shared"),
        };
        let usr = place.path().join("usr");
        let command = lent(place.path()).command(&folders, vec!["{masks}".into()]);
        let command: Vec<_> = command
            .iter()
            .map(|it| text(it).replace(&*text(usr.as_os_str()), "/usr"))
            .collect();
        assert_eq!(json!(command), case["command"]);
        assert_eq!(commands_file(|_| true), case["commands"]);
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
        assert!(ready.may_run);
        let shared = ready.shared.path().to_owned();
        let commands: Value = serde_json::from_slice(&fs::read(shared.join("commands.json"))?)?;
        assert!(
            !commands
                .to_string()
                .contains(&*text(place.path().as_os_str()))
        );
        assert!(fs::metadata(shared.join("filter"))?.len() > 0);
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
        engine.write(b"hello\n").await?;
        let mut told = String::new();
        engine.output.read_to_string(&mut told).await?;
        let told: Vec<_> = told.lines().collect();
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
        engine.end().await;
        Ok(())
    }

    async fn shell(script: &str) -> io::Result<Engine> {
        let mut command = Command::new("/bin/sh");
        command.args(["-c", script]);
        start(command, fs::File::open("/dev/null")?.into()).await
    }

    #[tokio::test]
    async fn an_engine_is_told_and_read_and_ends_with_its_input() -> io::Result<()> {
        let mut engine = shell("read -r line; echo \"told $line\"; cat").await?;
        engine.write(b"it\n").await?;
        let mut line = String::new();
        BufReader::new(&mut engine.output)
            .read_line(&mut line)
            .await?;
        assert_eq!(line, "told it\n");
        let began = Instant::now();
        engine.end().await;
        assert!(began.elapsed() < END);
        Ok(())
    }

    #[tokio::test]
    async fn an_engine_that_does_not_end_is_killed() -> io::Result<()> {
        let mut engine = shell("echo $$; exec sleep 60").await?;
        let mut line = String::new();
        BufReader::new(&mut engine.output)
            .read_line(&mut line)
            .await?;
        let process = Path::new("/proc").join(line.trim());
        assert!(process.exists());
        engine.end_within(Duration::from_millis(50)).await;
        assert!(!process.exists());
        // And one that nobody holds any more, at once.
        let Engine {
            mut output,
            input,
            keeper: Keeper { orders, ended },
        } = shell("exec sleep 60").await?;
        drop(orders);
        assert!(ended.await.is_ok());
        assert_eq!(output.read(&mut [0]).await?, 0);
        drop(input);
        Ok(())
    }

    #[tokio::test]
    async fn an_engine_that_is_not_there_is_an_error() -> io::Result<()> {
        let said = fs::File::open("/dev/null")?.into();
        assert!(start(Command::new("/none"), said).await.is_err());
        Ok(())
    }
}
