//! `jarvis-tools bridge`, the part of a download that runs inside its sandbox. Here it runs without
//! one, over a made-up job.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    fs,
    io::{Read as _, Write as _},
    net::{Shutdown, TcpListener, TcpStream},
    os::unix::net::UnixListener,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{
        Mutex, PoisonError,
        atomic::{AtomicU16, Ordering},
    },
    thread,
    time::Duration,
};

use serde_json::json;

struct Folder(PathBuf);

impl Folder {
    fn new(name: &str) -> Self {
        let folder = std::env::temp_dir().join(format!("jarvis-{name}-{}", std::process::id()));
        fs::create_dir_all(&folder).unwrap();
        Self(folder.canonicalize().unwrap())
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// Returns a port that was free a moment ago, and that no other test here was given. It is below those that
/// the kernel gives out by itself: of them, a client or a listener of anyone may take it in between.
fn free_port() -> u16 {
    static NEXT: AtomicU16 = AtomicU16::new(0);
    let own = u16::try_from(std::process::id() % 5000).unwrap() * 2;
    loop {
        let port = 20_000 + (own + NEXT.fetch_add(1, Ordering::Relaxed)) % 12_000;
        if TcpListener::bind(("127.0.0.1", port)).is_ok() {
            return port;
        }
    }
}

/// Starts the bridge. One at a time: a process that starts while `free_port` looks holds its listener
/// until it runs, and a client would reach that one.
fn start(folder: &Path, script: &str) -> (Child, u16) {
    static STARTS: Mutex<()> = Mutex::new(());
    let _one = STARTS.lock().unwrap_or_else(PoisonError::into_inner);
    let job = json!({"argv": ["/bin/sh", "-c", script], "env": {"ONLY": "this"}});
    fs::write(folder.join("job.json"), job.to_string()).unwrap();
    let port = free_port();
    let bridge = Command::new(env!("CARGO_BIN_EXE_jarvis-tools"))
        .arg("bridge")
        .arg(folder)
        .arg(port.to_string())
        .arg(folder.join("proxy"))
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    (bridge, port)
}

fn connect(port: u16) -> TcpStream {
    for _ in 0..200 {
        if let Ok(client) = TcpStream::connect(("127.0.0.1", port)) {
            return client;
        }
        thread::sleep(Duration::from_millis(25));
    }
    unreachable!("the bridge listens within five seconds")
}

#[test]
fn a_job_reaches_the_proxy_and_nothing_of_its_file_is_left() {
    let folder = Folder::new("bridge");
    let proxy = UnixListener::bind(folder.0.join("proxy")).unwrap();
    // It answers when the whole request is there, so each side ends on its own.
    thread::spawn(move || {
        for client in proxy.incoming().flatten() {
            let mut client = client;
            let mut asked = String::new();
            client.read_to_string(&mut asked).unwrap();
            client.write_all(format!("<{asked}>").as_bytes()).unwrap();
        }
    });
    let script = "echo \"$ONLY ${HOME-none}\"; pwd; \
                  until [ -e go ]; do sleep 0.05; done; [ -e job.json ] || exit 7";
    let (mut bridge, port) = start(&folder.0, script);

    for asked in ["one", "two"] {
        let mut client = connect(port);
        client.write_all(asked.as_bytes()).unwrap();
        client.shutdown(Shutdown::Write).unwrap();
        let mut said = String::new();
        client.read_to_string(&mut said).unwrap();
        assert_eq!(said, format!("<{asked}>"));
    }
    fs::write(folder.0.join("go"), "").unwrap();

    assert_eq!(bridge.wait().unwrap().code(), Some(7));
    let mut said = String::new();
    bridge.stdout.unwrap().read_to_string(&mut said).unwrap();
    assert_eq!(said, format!("this none\n{}\n", folder.0.display()));
}

#[test]
fn a_job_that_a_signal_ended_is_told_as_a_shell_does() {
    let folder = Folder::new("bridge-signal");
    let (mut bridge, _) = start(&folder.0, "kill -9 $$");

    assert_eq!(bridge.wait().unwrap().code(), Some(128 + 9));
}
