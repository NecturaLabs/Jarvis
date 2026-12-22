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
    os::unix::net::UnixStream,
    path::{Component, Path, PathBuf},
    process::Command,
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
    /// A compiled seccomp filter, as `bwrap --seccomp` reads it.
    filter: PathBuf,
    open_files: u32,
    /// A socket where the other side opens a way out for one command. Without it there is none.
    #[serde(default)]
    network: Option<PathBuf>,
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
    /// Open while the command starts, and read by it.
    _filter: File,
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
        for (name, value) in &self.settings.environment {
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
        let mut nothing = self.base(Duration::from_secs(10), &[])?;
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
    fn base(&self, limit: Duration, more: &[OsString]) -> io::Result<Confined> {
        use rustix::io::{FdFlags, fcntl_setfd};
        use std::os::fd::AsRawFd;
        let filter = File::open(&self.settings.filter)?;
        fcntl_setfd(&filter, FdFlags::empty())?;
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
            .arg("--bind")
            .args([&self.folder, &self.folder])
            .arg("--chdir")
            .arg(&self.folder);
        for (name, value) in &self.settings.environment {
            command.args(["--setenv", name, value]);
        }
        command.arg("--");
        Ok(Confined {
            command,
            way_out: None,
            _filter: filter,
        })
    }

    pub(crate) fn command(&self, stage: &Stage, limit: Duration) -> io::Result<Confined> {
        let way_out = self.settings.network.as_deref().map(WayOut::open);
        let way_out = way_out.transpose()?;
        let mut more: Vec<OsString> = vec![];
        if let Some(way) = &way_out {
            more.extend(["--bind".into(), way.door.clone().into(), DOOR.into()]);
            more.extend(["--ro-bind".into(), way.key.clone().into(), KEY.into()]);
            let program = self.program.clone().into();
            more.extend(["--ro-bind".into(), program, BRIDGE.into()]);
        }
        let mut confined = self.base(limit, &more)?;
        confined.way_out = way_out;
        if confined.way_out.is_some() {
            confined.command.args([BRIDGE, "--bridge", DOOR, KEY, "--"]);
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
}

impl Confined {
    /// The command is over. Returns what the other side has to say about its connections.
    pub fn end(self) -> Option<String> {
        self.way_out?.close()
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

/// Inside a command's sandbox: lead programs that speak to a proxy on this computer to the
/// socket at `door`, and run `command` meanwhile. Returns its exit status.
pub fn bridge(door: &Path, key: &Path, command: &[OsString]) -> io::Result<i32> {
    use std::{
        net::{Ipv4Addr, TcpListener},
        os::unix::process::ExitStatusExt,
        sync::{Arc, Mutex},
    };
    /// Connections at once. The proxy has the same limit.
    const CONNECTIONS: usize = 16;
    let [program, args @ ..] = command else {
        return Err(invalid("No command."));
    };
    let key = fs::read_to_string(key)?;
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0))?;
    let proxy = format!("http://{}@{}", key.trim(), listener.local_addr()?);
    let door = door.to_owned();
    std::thread::spawn(move || {
        let open = Arc::new(Mutex::new(0usize));
        for client in listener.incoming().flatten() {
            {
                let mut open = open.lock().unwrap_or_else(|broken| broken.into_inner());
                if *open >= CONNECTIONS {
                    continue;
                }
                *open += 1;
            }
            let (door, open) = (door.clone(), open.clone());
            std::thread::spawn(move || {
                if let Ok(server) = UnixStream::connect(door) {
                    relay(client, server);
                }
                *open.lock().unwrap_or_else(|broken| broken.into_inner()) -= 1;
            });
        }
    });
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

/// Pass bytes both ways until both ends are done.
fn relay(client: std::net::TcpStream, server: UnixStream) {
    let Ok((mut from_client, mut to_client)) = client.try_clone().map(|copy| (copy, client)) else {
        return;
    };
    let Ok((mut from_server, mut to_server)) = server.try_clone().map(|copy| (copy, server)) else {
        return;
    };
    let up = std::thread::spawn(move || {
        let _ = pass(&mut from_client, &mut to_server);
        let _ = to_server.shutdown(Shutdown::Write);
    });
    let _ = pass(&mut from_server, &mut to_client);
    // The proxy has closed: what the client still sends reaches nobody.
    let _ = to_client.shutdown(Shutdown::Both);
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
