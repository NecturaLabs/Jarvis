//! Commands in a sandbox of their own, for a program that runs beside them as the same user.
//!
//! Every command gets a process list of its own, so it can neither see nor open the program that
//! started it, and nothing it starts outlives it. This part is built here, whatever the file says.
//! The file only names what a command may see.
use crate::{process::Stage, trust};
use serde::Deserialize;
use serde_json::Value;
use std::{
    collections::BTreeMap,
    ffi::OsString,
    fs::{self, File},
    io::{self, BufRead, BufReader, Read, Write},
    net::Shutdown,
    os::unix::net::{UnixListener, UnixStream},
    path::{Component, Path, PathBuf},
    process::Command,
    sync::atomic::{AtomicUsize, Ordering},
    time::Duration,
};

const BWRAP: &str = "/usr/bin/bwrap";
const PRLIMIT: &str = "/usr/bin/prlimit";
const BASH: &str = "/usr/bin/bash";
/// Where a command finds the way out, and the program that leads there.
const DOOR: &str = "/run/network.sock";
const KEY: &str = "/run/network-key";
const BRIDGE: &str = "/run/bridge";
/// The other side answers at once: it only opens or closes a socket.
const ANSWER: Duration = Duration::from_secs(10);
const LONGEST_ANSWER: u64 = 16 * 1024;
const LONGEST_FILE: u64 = 4 * 1024 * 1024;
/// Bytes a command that may change nothing can write where its scratch folder was.
const SCRATCH: &str = "134217728";
/// Commands of one chat that serve an app at once.
const SERVE: usize = 2;
/// What stands before the port and the ID of one in the name of its socket until it has an ID.
const BEGINS: &str = "begins";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Mount {
    from: PathBuf,
    to: PathBuf,
    #[serde(default)]
    write: bool,
    /// Leave it out when this computer does not have it.
    #[serde(default)]
    optional: bool,
}

/// What the program on the other side says about commands. It is read once, at the start.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Settings {
    mounts: Vec<Mount>,
    /// Links by their place, such as `/bin` to `usr/bin`.
    #[serde(default)]
    links: BTreeMap<PathBuf, PathBuf>,
    /// Files under /proc that a command cannot read.
    #[serde(default)]
    unreadable: Vec<PathBuf>,
    environment: BTreeMap<String, String>,
    /// What replaces a variable for a command that may write in one folder only.
    #[serde(default)]
    one_folder: BTreeMap<String, String>,
    /// A compiled seccomp filter, as `bwrap --seccomp` reads it.
    filter: PathBuf,
    open_files: u32,
    /// A socket where the other side opens a way out for one command. Without it there is none.
    #[serde(default)]
    network: Option<PathBuf>,
    /// A folder where the server of a command gets a socket, for whoever the other side lets in there.
    #[serde(default)]
    apps: Option<PathBuf>,
}

/// Where one command may write. The program on the other side decides it before the command starts.
#[derive(Clone, Debug, Default)]
pub struct Reach {
    /// Nothing in the project can be changed, and what the command writes elsewhere is gone after it.
    pub read_only: bool,
    /// The only folder of the project that can be changed, by its path from the project.
    pub folder: Option<PathBuf>,
    /// What the model is told of it, after the output.
    pub note: String,
}

/// How every command of this process starts.
pub struct Confinement {
    settings: Settings,
    folder: PathBuf,
    /// This program, which a command with a network starts as its bridge.
    program: PathBuf,
}

/// One command, ready to start. What it needs is kept until it is over.
pub(crate) struct Confined {
    pub command: Command,
    way_out: Option<WayOut>,
    way_in: Option<WayIn>,
    /// Open while the command starts, and read by it.
    _open: Vec<File>,
}

fn invalid(text: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, text.into())
}
fn plain(path: &Path) -> bool {
    path.is_absolute()
        && path
            .components()
            .all(|part| matches!(part, Component::RootDir | Component::Normal(_)))
}
/// Whether one holds the other, or they are the same.
fn touches(one: &Path, other: &Path) -> bool {
    trust::under(one, other) || trust::under(other, one)
}

impl Confinement {
    /// Read `file` and make sure a command can start this way. `state` is what no command may see.
    pub fn load(file: &Path, folder: &Path, state: &Path) -> io::Result<Self> {
        let file = file.canonicalize()?;
        let mut text = String::new();
        File::open(&file)?
            .take(LONGEST_FILE)
            .read_to_string(&mut text)?;
        let settings: Settings = serde_json::from_str(&text)?;
        let own = Self {
            settings,
            folder: trust::canonical(folder)?,
            program: std::env::current_exe()?.canonicalize()?,
        };
        own.check(&file, &trust::canonical(state)?)?;
        own.probe()?;
        Ok(own)
    }

    fn check(&self, file: &Path, state: &Path) -> io::Result<()> {
        if touches(&self.folder, state) {
            return Err(invalid("The project and the private folder overlap."));
        }
        let variables = &self.settings;
        if variables.apps.is_some() && variables.network.is_none() {
            return Err(invalid("What a command serves needs a network."));
        }
        for (name, value) in variables.environment.iter().chain(&variables.one_folder) {
            if name.is_empty() || name.contains(['=', '\0']) || value.contains('\0') {
                return Err(invalid(format!("Invalid variable {name:?} for commands.")));
            }
        }
        for place in self.settings.links.keys() {
            self.place(place)?;
        }
        for hidden in &self.settings.unreadable {
            if !plain(hidden) || !hidden.starts_with("/proc") {
                return Err(invalid(format!("{} is not in /proc.", hidden.display())));
            }
        }
        for mount in &self.settings.mounts {
            self.place(&mount.to)?;
            let source = match mount.from.canonicalize() {
                Ok(source) => source,
                Err(_) if mount.optional => continue,
                Err(error) => {
                    return Err(invalid(format!("{}: {error}", mount.from.display())));
                }
            };
            if touches(&source, &self.folder) {
                // It is mounted anyway, and a command could put a link in the place of a part of it.
                return Err(invalid(format!(
                    "{} is part of the project.",
                    mount.from.display()
                )));
            }
            let shows = |private: &Path| touches(&source, private);
            let network = self.settings.network.as_deref();
            if shows(state)
                || shows(file)
                || shows(Path::new("/proc"))
                || network.is_some_and(shows)
                || self.settings.apps.as_deref().is_some_and(shows)
                || mount.write && trust::under(&self.program, &source)
            {
                return Err(invalid(format!(
                    "Commands must not get {}.",
                    mount.from.display()
                )));
            }
        }
        Ok(())
    }
    /// What the sandbox itself fills stays its own.
    fn place(&self, to: &Path) -> io::Result<()> {
        let own = ["/proc", "/dev", "/run"].map(Path::new);
        if !plain(to) || to == Path::new("/") || own.iter().any(|place| to.starts_with(place)) {
            return Err(invalid(format!(
                "Nothing can be put at {} for commands.",
                to.display()
            )));
        }
        Ok(())
    }

    /// A command that does nothing, so a sandbox that cannot start is known before any request.
    fn probe(&self) -> io::Result<()> {
        let mut nothing = self.base(Duration::from_secs(10), &[], &Reach::default())?;
        let done = nothing.command.arg("/usr/bin/true").output()?;
        if done.status.success() {
            return Ok(());
        }
        let why = String::from_utf8_lossy(&done.stderr);
        let why = why.lines().next().unwrap_or("no reason given");
        Err(io::Error::other(format!(
            "The sandbox for commands does not start: {why}"
        )))
    }

    /// Everything before the command itself.
    fn base(&self, limit: Duration, more: &[OsString], reach: &Reach) -> io::Result<Confined> {
        use rustix::io::{FdFlags, fcntl_setfd};
        use std::os::fd::AsRawFd;
        let filter = File::open(&self.settings.filter)?;
        fcntl_setfd(&filter, FdFlags::empty())?;
        let mut open = vec![];
        let folder = reach.folder.as_deref().filter(|_| !reach.read_only);
        let mut command = Command::new(PRLIMIT);
        command
            .env_clear()
            .arg(format!("--cpu={}", limit.as_secs().max(1)))
            .arg(format!("--nofile={}", self.settings.open_files))
            .args(["--", BWRAP])
            // Its own process list, network and everything else, and no way to make another.
            .args(["--unshare-all", "--unshare-user", "--disable-userns"])
            .args(["--assert-userns-disabled", "--die-with-parent"])
            .args(["--new-session", "--clearenv", "--cap-drop", "ALL"])
            .arg("--seccomp")
            .arg(filter.as_raw_fd().to_string());
        for mount in &self.settings.mounts {
            if mount.write && reach.read_only {
                command.args(["--size", SCRATCH, "--tmpfs"]).arg(&mount.to);
                continue;
            }
            command
                .arg(match (mount.write, mount.optional) {
                    (true, true) => "--bind-try",
                    (true, false) => "--bind",
                    (false, true) => "--ro-bind-try",
                    (false, false) => "--ro-bind",
                })
                .args([&mount.from, &mount.to]);
        }
        for (place, target) in &self.settings.links {
            command.arg("--symlink").args([target, place]);
        }
        command.args(["--proc", "/proc"]);
        for hidden in &self.settings.unreadable {
            command.args(["--ro-bind", "/dev/null"]).arg(hidden);
        }
        command
            .args(["--dev", "/dev", "--tmpfs", "/run"])
            .args(more)
            .arg(if reach.read_only || folder.is_some() {
                "--ro-bind"
            } else {
                "--bind"
            })
            .args([&self.folder, &self.folder]);
        if let Some(folder) = folder {
            let only = self.only(folder)?;
            fcntl_setfd(&only, FdFlags::empty())?;
            command
                .arg("--bind-fd")
                .arg(only.as_raw_fd().to_string())
                .arg(self.folder.join(folder));
            open.push(only);
        }
        command.arg("--chdir").arg(&self.folder);
        let variables = &self.settings;
        let changed = variables.one_folder.iter().filter(|_| folder.is_some());
        for (name, value) in variables.environment.iter().chain(changed) {
            command.args(["--setenv", name, value]);
        }
        command.arg("--");
        open.push(filter);
        Ok(Confined {
            command,
            way_out: None,
            way_in: None,
            _open: open,
        })
    }
    /// Open a folder of the project by its names, so that a link in it leads nowhere else.
    fn only(&self, folder: &Path) -> io::Result<File> {
        use rustix::fs::{Mode, OFlags, open, openat};
        let flags = OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::PATH | OFlags::CLOEXEC;
        let mut found = open(&self.folder, flags, Mode::empty())?;
        let mut deeper = false;
        for part in folder.components() {
            let Component::Normal(name) = part else {
                return Err(invalid("This is no folder of the project."));
            };
            found = openat(&found, name, flags, Mode::empty())?;
            deeper = true;
        }
        if !deeper {
            return Err(invalid("This is no folder of the project."));
        }
        Ok(found.into())
    }

    pub(crate) fn command(
        &self,
        stage: &Stage,
        limit: Duration,
        reach: &Reach,
        port: Option<u16>,
    ) -> io::Result<Confined> {
        use std::os::fd::AsRawFd;
        let way_out = self.settings.network.as_deref().map(WayOut::open);
        let way_out = way_out.transpose()?;
        let mut more: Vec<OsString> = vec![];
        if let Some(way) = &way_out {
            more.extend(["--bind".into(), way.door.clone().into(), DOOR.into()]);
            more.extend(["--ro-bind".into(), way.key.clone().into(), KEY.into()]);
            let program = self.program.clone().into();
            more.extend(["--ro-bind".into(), program, BRIDGE.into()]);
        }
        let mut confined = self.base(limit, &more, reach)?;
        confined.way_out = way_out;
        if confined.way_out.is_some() {
            confined.command.args([BRIDGE, "--bridge", DOOR, KEY]);
            if let Some(port) = port {
                let apps = self.settings.apps.as_deref();
                let apps = apps.ok_or_else(|| invalid("Nothing is served here."))?;
                let (way, door) = WayIn::open(apps, port)?;
                let number = door.as_raw_fd().to_string();
                confined.command.args([number, port.to_string()]);
                confined.way_in = Some(way);
                confined._open.push(door);
            }
            confined.command.arg("--");
        }
        match stage {
            Stage::Direct(args) => confined.command.args(args),
            Stage::Shell(script) => {
                let shell = [BASH, "--noprofile", "--norc", "-c", script];
                confined.command.args(shell)
            }
        };
        Ok(confined)
    }

    /// Why no command may serve an app now, if so.
    pub(crate) fn serves_no_more(&self) -> Option<String> {
        let Some(apps) = &self.settings.apps else {
            return Some("Not started. No port of a command can be opened here.".into());
        };
        let names = fs::read_dir(apps).into_iter().flatten().flatten();
        let names = names.map(|entry| entry.file_name().to_string_lossy().into_owned());
        let served: Vec<_> = names.filter(|name| name.ends_with(".sock")).collect();
        (served.len() >= SERVE).then(|| {
            let ids = served.iter().filter_map(|name| name.split('.').next());
            let mut ids: Vec<_> = ids.collect();
            ids.sort_unstable();
            format!(
                "Not started. {SERVE} commands serve an app already: {}. End one with stop_command.",
                ids.join(", ")
            )
        })
    }
}

impl Reach {
    /// Whether it leaves the whole project open.
    pub fn everything(&self) -> bool {
        !self.read_only && self.folder.is_none()
    }
    /// What the model reads after the output of a command with this reach.
    pub(crate) fn said(&self, connections: Option<String>) -> Option<String> {
        let own = (!self.note.is_empty()).then(|| self.note.clone());
        let notes: Vec<_> = [own, connections].into_iter().flatten().collect();
        (!notes.is_empty()).then(|| notes.join("\n"))
    }
}

impl Confined {
    /// The command itself, and what tells whether the other side has it end now.
    pub fn parts(&mut self) -> (&mut Command, impl Fn() -> bool) {
        let way_out = self.way_out.as_ref();
        (&mut self.command, move || {
            way_out.is_some_and(WayOut::is_shut)
        })
    }
    /// The command goes on under this ID, and what it serves is found by it.
    pub fn named(&mut self, id: &str) {
        if let Some(way) = &mut self.way_in {
            way.named(id);
        }
    }
    /// The command is over. Returns what the other side has to say about its connections.
    pub fn end(self) -> Option<String> {
        self.way_out?.close()
    }
}

impl crate::tasks::Beside for Confined {
    fn is_shut(&self) -> bool {
        self.way_out.as_ref().is_some_and(WayOut::is_shut)
    }
    fn end(self: Box<Self>) -> Option<String> {
        Self::end(*self)
    }
}

/// The way to what one command serves. Its socket is gone once this is dropped.
struct WayIn {
    socket: PathBuf,
    port: u16,
}

impl WayIn {
    /// The socket is made here and only its open end goes into the sandbox, so a command never finds the
    /// folder that holds it.
    fn open(apps: &Path, port: u16) -> io::Result<(Self, File)> {
        use rustix::io::{FdFlags, fcntl_setfd};
        static BEGUN: AtomicUsize = AtomicUsize::new(0);
        let number = BEGUN.fetch_add(1, Ordering::Relaxed);
        let socket = apps.join(format!("{BEGINS}{number}.{port}.sock"));
        match fs::remove_file(&socket) {
            Err(error) if error.kind() != io::ErrorKind::NotFound => return Err(error),
            _ => {}
        }
        let door = std::os::fd::OwnedFd::from(UnixListener::bind(&socket)?);
        let way = Self { socket, port };
        fcntl_setfd(&door, FdFlags::empty())?;
        Ok((way, door.into()))
    }
    fn named(&mut self, id: &str) {
        let name = self
            .socket
            .with_file_name(format!("{id}.{}.sock", self.port));
        if fs::rename(&self.socket, &name).is_ok() {
            self.socket = name;
        }
    }
}
impl Drop for WayIn {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.socket);
    }
}

/// The way out of one command. The other side closes it when this connection ends.
struct WayOut {
    line: BufReader<UnixStream>,
    door: PathBuf,
    key: PathBuf,
}

impl WayOut {
    fn open(network: &Path) -> io::Result<Self> {
        let stream = UnixStream::connect(network)?;
        stream.set_read_timeout(Some(ANSWER))?;
        stream.set_write_timeout(Some(ANSWER))?;
        let mut line = BufReader::new(stream);
        let opened = read(&mut line)?;
        // Both are names of files beside the socket, never paths to somewhere else.
        let beside = |field: &str| {
            let name = opened[field].as_str().unwrap_or_default();
            let mut parts = Path::new(name).components();
            match (parts.next(), parts.next()) {
                (Some(Component::Normal(_)), None) => Ok(network.with_file_name(name)),
                _ => Err(invalid("No way out for this command.")),
            }
        };
        Ok(Self {
            door: beside("socket")?,
            key: beside("key")?,
            line,
        })
    }
    /// Whether the other side said something, or is gone. It does so only to end the command.
    fn is_shut(&self) -> bool {
        use rustix::event::{PollFd, PollFlags, Timespec, poll};
        let mut line = [PollFd::new(self.line.get_ref(), PollFlags::IN)];
        let now = Timespec {
            tv_sec: 0,
            tv_nsec: 0,
        };
        poll(&mut line, Some(&now)).is_ok_and(|ready| ready > 0)
    }
    fn close(mut self) -> Option<String> {
        self.line.get_ref().shutdown(Shutdown::Write).ok()?;
        let said = read(&mut self.line).ok()?;
        let note = said["note"].as_str()?.trim();
        (!note.is_empty()).then(|| note.to_owned())
    }
}
fn read(line: &mut BufReader<UnixStream>) -> io::Result<Value> {
    let mut text = String::new();
    line.by_ref().take(LONGEST_ANSWER).read_line(&mut text)?;
    Ok(serde_json::from_str(&text)?)
}

/// Runs `serve` for each one that comes, on a thread of its own and for `most` at once.
fn attends<C: Send + 'static>(
    mut next: impl FnMut() -> io::Result<C> + Send + 'static,
    most: usize,
    serve: impl Fn(C) + Send + Sync + 'static,
) {
    use std::sync::{Arc, Mutex};
    let (open, serve) = (Arc::new(Mutex::new(0usize)), Arc::new(serve));
    std::thread::spawn(move || {
        loop {
            let Ok(client) = next() else {
                // No room for another file, most likely.
                std::thread::sleep(Duration::from_millis(50));
                continue;
            };
            {
                let mut open = open.lock().unwrap_or_else(|broken| broken.into_inner());
                if *open >= most {
                    continue;
                }
                *open += 1;
            }
            let (serve, open) = (serve.clone(), open.clone());
            std::thread::spawn(move || {
                serve(client);
                *open.lock().unwrap_or_else(|broken| broken.into_inner()) -= 1;
            });
        }
    });
}

/// Inside a command's sandbox: lead programs that speak to a proxy on this computer to the
/// socket at `door`, and run `command` meanwhile. Whoever comes in at the open socket `served` is led to
/// that port of the sandbox. Returns the exit status of the command.
pub fn bridge(
    door: &Path,
    key: &Path,
    served: Option<(std::os::fd::RawFd, u16)>,
    command: &[OsString],
) -> io::Result<i32> {
    use std::{
        net::{Ipv4Addr, Ipv6Addr, TcpListener, TcpStream},
        os::unix::process::ExitStatusExt,
    };
    /// Connections at once. The proxy has the same limit.
    const CONNECTIONS: usize = 16;
    /// Of a browser that opens what the command serves.
    const VISITS: usize = 64;
    let [program, args @ ..] = command else {
        return Err(invalid("No command."));
    };
    let key = fs::read_to_string(key)?;
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0))?;
    let proxy = format!("http://{}@{}", key.trim(), listener.local_addr()?);
    let door = door.to_owned();
    let next = move || Ok(listener.accept()?.0);
    attends(next, CONNECTIONS, move |client: TcpStream| {
        if let Ok(server) = UnixStream::connect(&door) {
            relay(client, server);
        }
    });
    if let Some((number, port)) = served {
        let visits = given(number)?;
        let next = move || Ok(visits.accept()?.0);
        attends(next, VISITS, move |client: UnixStream| {
            // A server that listens on "localhost" may have only one of the two.
            let server = TcpStream::connect((Ipv4Addr::LOCALHOST, port))
                .or_else(|_| TcpStream::connect((Ipv6Addr::LOCALHOST, port)));
            if let Ok(server) = server {
                relay(client, server);
            }
        });
    }
    let mut run = Command::new(program);
    run.args(args);
    for name in ["http_proxy", "https_proxy", "all_proxy"] {
        run.env(name, &proxy).env(name.to_ascii_uppercase(), &proxy);
    }
    // The command's own servers: this loopback is the sandbox's, not the computer's.
    for name in ["no_proxy", "NO_PROXY"] {
        run.env(name, "localhost,127.0.0.1,::1");
    }
    let status = run.status()?;
    Ok(status
        .code()
        .unwrap_or_else(|| 128 + status.signal().unwrap_or(0)))
}

/// The listening socket that this program was started with, which nothing it starts gets.
fn given(number: std::os::fd::RawFd) -> io::Result<UnixListener> {
    use rustix::io::{FdFlags, fcntl_setfd};
    use std::os::fd::{FromRawFd, OwnedFd};
    if number <= 2 {
        return Err(invalid("No socket to serve at."));
    }
    // SAFETY: Whoever started this program opened the socket under this number for it, and nothing here
    // took the number before: it was in use from the start.
    let door = unsafe { OwnedFd::from_raw_fd(number) };
    fcntl_setfd(&door, FdFlags::CLOEXEC)?;
    Ok(UnixListener::from(door))
}

/// Either end of a connection.
trait End: Read + Write + Send + Sized + 'static {
    fn copy(&self) -> io::Result<Self>;
    fn shut(&self, how: Shutdown) -> io::Result<()>;
}
impl End for std::net::TcpStream {
    fn copy(&self) -> io::Result<Self> {
        self.try_clone()
    }
    fn shut(&self, how: Shutdown) -> io::Result<()> {
        self.shutdown(how)
    }
}
impl End for UnixStream {
    fn copy(&self) -> io::Result<Self> {
        self.try_clone()
    }
    fn shut(&self, how: Shutdown) -> io::Result<()> {
        self.shutdown(how)
    }
}

/// Pass bytes both ways until both ends are done.
fn relay(client: impl End, server: impl End) {
    let Ok((mut from_client, mut to_client)) = client.copy().map(|copy| (copy, client)) else {
        return;
    };
    let Ok((mut from_server, mut to_server)) = server.copy().map(|copy| (copy, server)) else {
        return;
    };
    let up = std::thread::spawn(move || {
        let _ = pass(&mut from_client, &mut to_server);
        let _ = to_server.shut(Shutdown::Write);
    });
    let _ = pass(&mut from_server, &mut to_client);
    // The other end has closed: what the client still sends reaches nobody.
    let _ = to_client.shut(Shutdown::Both);
    let _ = up.join();
}
fn pass(from: &mut impl Read, to: &mut impl Write) -> io::Result<()> {
    let mut buffer = [0; 64 * 1024];
    loop {
        match from.read(&mut buffer)? {
            0 => return Ok(()),
            n => to.write_all(&buffer[..n])?,
        }
    }
}
