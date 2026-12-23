//! `run_command`: what its sandbox is told to show, what is said of it, and the commands that go on in
//! the background. Nothing is run here.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    collections::BTreeSet,
    env,
    ffi::{OsStr, OsString},
    fs,
    net::SocketAddr,
    os::{
        fd::AsRawFd as _,
        unix::{
            ffi::OsStrExt as _,
            fs::{PermissionsExt as _, symlink},
        },
    },
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};

use jarvis_system::{
    folder::Private,
    scope::{Job, Later, Ran, Runner, Stop, Trouble},
};
use jarvis_tools_pc::commands::Commands;
use serde_json::{Value, json};

/// Nearer than the time that every command here is asked with.
const FAR: Duration = Duration::from_secs(1_000_000_000);

/// Keeps the command lines it is given, and says that each ended in one way.
struct Stand {
    ran: (Option<i32>, &'static str),
    asked: Mutex<Vec<Vec<OsString>>>,
}

impl Runner for Stand {
    fn run(&self, job: Job, _: Stop) -> Later<'_, Result<Ran, Trouble>> {
        let numbers: Vec<OsString> = job
            .given
            .iter()
            .map(|file| file.as_raw_fd().to_string().into())
            .collect();
        let named = |at: usize| job.command[at].as_bytes().ends_with(b"bind-fd");
        let named = (0..job.command.len()).filter(|at| named(*at));
        let mut named: Vec<_> = named.map(|at| job.command[at + 1].clone()).collect();
        let mut given = numbers;
        named.sort();
        given.sort();
        assert_eq!(named, given, "each open file is mounted");
        assert!(job.until.is_some_and(|until| until.left() > FAR));
        self.asked.lock().unwrap().push(job.command);
        let (status, output) = self.ran;
        let ran = Ran {
            status,
            output: output.to_owned(),
            ended: true,
        };
        Box::pin(async move { Ok(ran) })
    }
}

/// A home with one project, which goes with it.
struct Home(Private);

impl Home {
    fn new() -> Self {
        let home = Self(Private::new(&env::temp_dir(), "jarvis-coding-").unwrap());
        fs::create_dir_all(home.project()).unwrap();
        home
    }

    fn path(&self) -> PathBuf {
        self.0.path().canonicalize().unwrap()
    }

    fn project(&self) -> PathBuf {
        self.path().join("Projects/game")
    }

    fn setting(&self) -> Value {
        json!({
            "boundary": {
                "home": self.path(),
                "read_roots": [self.path()],
                "write_roots": [self.path().join("Projects")],
                "deny": [],
                "deny_paths": [],
                "protected": [],
                "hidden_allow": [],
                "workspace": null,
                "workspace_given": null,
                "opens_every_name": false,
            },
            "tools": [],
            "author": "Ada",
            "bwrap": "/usr/bin/bwrap",
            "background_max_s": 60.0,
            "max_background": 1,
            "timeout_s": 20.0,
            "memory_max_mib": 256,
            "cpu_percent": 100,
            "tasks_max": 16,
            "room": 1000,
        })
    }

    async fn run(&self, ran: (Option<i32>, &'static str)) -> (Value, Vec<Vec<OsString>>) {
        let stand = Arc::new(Stand {
            ran,
            asked: Mutex::default(),
        });
        let args = json!({
            "command": "ls",
            "folder": self.project(),
            "unit": "jarvis-coding-test",
            "until": 1e12,
        });
        let setting = self.setting();
        let commands = Commands::new(stand.clone());
        let said = commands
            .call("run_command", args, setting, Stop::default())
            .await
            .unwrap();
        drop(commands);
        let asked = stand.asked.lock().unwrap().clone();
        (said, asked)
    }
}

/// Whether `path` is mounted read-only.
fn is_guarded(command: &[OsString], path: &Path) -> bool {
    command
        .windows(3)
        .any(|mount| mount[0] == "--ro-bind-fd" && mount[2] == path)
}

/// What a command that still runs in the folder above can do at any moment.
#[tokio::test]
async fn a_folder_swapped_for_a_link_after_the_check_is_not_opened() {
    let home = Home::new();
    let victim = home.path().join("Projects/other");
    fs::create_dir(&victim).unwrap();
    fs::remove_dir(home.project()).unwrap();
    symlink(&victim, home.project()).unwrap();
    let (said, asked) = home.run((Some(0), "")).await;
    let text = said["failed"]["text"].as_str().unwrap();
    assert!(text.contains("folder changed"), "{text}");
    assert!(asked.is_empty());
}

#[tokio::test]
async fn nothing_runs_when_gits_folders_cannot_be_read() {
    let home = Home::new();
    let modules = home.project().join(".git/modules");
    fs::create_dir_all(&modules).unwrap();
    fs::set_permissions(&modules, fs::Permissions::from_mode(0o0)).unwrap();
    let (said, asked) = home.run((Some(0), "")).await;
    fs::set_permissions(&modules, fs::Permissions::from_mode(0o700)).unwrap();
    assert_eq!(said["failed"]["text"], "the command could not be started.");
    assert!(asked.is_empty());
}

/// A command can name a submodule's folder as it likes, and one that is no text is guarded as well.
#[tokio::test]
async fn git_folders_with_any_name_are_guarded() {
    let home = Home::new();
    let git = home.project().join(".git");
    let odd = git.join("modules/a").join(OsStr::from_bytes(b"b\xff"));
    let deep = odd.join("modules/c");
    let side = git.join("worktrees").join(OsStr::from_bytes(b"\xfe"));
    for folder in [&git, &odd, &deep, &side] {
        fs::create_dir_all(folder).unwrap();
        fs::write(folder.join("HEAD"), "ref: refs/heads/main\n").unwrap();
        fs::write(folder.join("config"), "").unwrap();
    }
    let (said, asked) = home.run((Some(0), "")).await;
    assert_eq!(said["done"]["text"], "Exit status 0.\n");
    for folder in [git, odd, deep, side] {
        assert!(is_guarded(&asked[0], &folder.join("config")), "{folder:?}");
    }
}

#[tokio::test]
async fn a_sandbox_that_could_not_be_set_up_did_nothing() {
    let home = Home::new();
    let (said, _) = home.run((Some(126), "run_command: no fence")).await;
    let done = &said["done"];
    assert_eq!(
        done["text"],
        "Failed: the command's sandbox could not be set up, so nothing ran.\nrun_command: no fence"
    );
    assert_eq!(
        (&done["ok"], &done["acted"]),
        (&json!(false), &json!(false))
    );
    let (said, _) = home.run((Some(126), "a program's own 126")).await;
    assert_eq!(said["done"]["acted"], true);
    let (said, _) = home.run((None, "")).await;
    let text = said["done"]["text"].as_str().unwrap();
    assert!(text.contains("everything it started was ended"), "{text}");
}

/// Programs that run until they are stopped, and listen in one place.
#[derive(Default)]
struct Servers {
    listen: BTreeSet<SocketAddr>,
    /// They are never seen to be gone.
    stay: bool,
    /// They end by themselves after a moment.
    end: bool,
    running: Arc<AtomicUsize>,
    /// The scopes that were started: a server listens in its own.
    units: Mutex<BTreeSet<String>>,
    asked: Mutex<Vec<Vec<OsString>>>,
}

impl Runner for Servers {
    fn run(&self, job: Job, stop: Stop) -> Later<'_, Result<Ran, Trouble>> {
        self.asked.lock().unwrap().push(job.command.clone());
        assert!(job.until.is_some_and(|until| until.left() > FAR));
        let running = self.running.clone();
        let ended = !self.stay;
        running.fetch_add(1, Ordering::SeqCst);
        self.units.lock().unwrap().insert(job.unit.clone());
        if self.end {
            let output = String::new();
            let status = Some(3);
            return Box::pin(async move {
                Ok(Ran {
                    status,
                    output,
                    ended,
                })
            });
        }
        Box::pin(async move {
            while !stop.is_set() {
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
            running.fetch_sub(1, Ordering::SeqCst);
            drop(job); // with what it holds until nothing is left
            Err(Trouble::Stopped { ended })
        })
    }

    fn listeners(&self, unit: &str) -> BTreeSet<SocketAddr> {
        let is_started = self.units.lock().unwrap().contains(unit);
        if !is_started || self.running.load(Ordering::SeqCst) == 0 {
            return BTreeSet::new();
        }
        self.listen.clone()
    }
}

fn servers(listen: &[&str]) -> (Arc<Servers>, Commands) {
    let servers = Arc::new(Servers {
        listen: listen.iter().map(|at| at.parse().unwrap()).collect(),
        ..Servers::default()
    });
    (servers.clone(), Commands::new(servers))
}

async fn start(commands: &Commands, home: &Home, id: &str, whose: &str) -> Value {
    let said = start_until(commands, home, (id, whose), Stop::default()).await;
    said["done"].clone()
}

async fn start_until(
    commands: &Commands,
    home: &Home,
    (id, whose): (&str, &str),
    stop: Stop,
) -> Value {
    let args = json!({
        "command": "serve it",
        "folder": home.project(),
        "unit": format!("jarvis-coding-{id}"),
        "until": 1e12,
        "id": id,
        "whose": whose,
    });
    let said = commands.call("start_command", args, home.setting(), stop);
    said.await.unwrap()
}

async fn stop(commands: &Commands, id: &str, whose: &str) -> Value {
    let args = json!({"id": id, "whose": whose});
    let said = commands.call("stop_command", args, Value::Null, Stop::default());
    said.await.unwrap()
}

#[tokio::test]
async fn a_server_goes_on_until_it_is_stopped() {
    let home = Home::new();
    let (servers, commands) = servers(&["127.0.0.1:5173"]);
    let done = start(&commands, &home, "a", "me").await;
    let text = done["text"].as_str().unwrap();
    assert!(text.contains("http://127.0.0.1:5173/"), "{text}");
    assert!(text.contains("at most 0.0166667 hours"), "{text}");
    let line = servers.asked.lock().unwrap()[0].clone();
    assert!(line.contains(&"RuntimeMaxSec=60".into()));
    let at = line.iter().position(|word| word == "HOST").unwrap();
    assert_eq!(line[at + 1], "127.0.0.1");

    // One at once, but another conversation has its own.
    let full = start(&commands, &home, "b", "me").await;
    let text = full["text"].as_str().unwrap();
    assert!(
        text.contains("already run: a (serve it). Stop one"),
        "{text}"
    );
    assert_eq!(
        (&full["ok"], &full["acted"]),
        (&json!(false), &json!(false))
    );
    assert_eq!(start(&commands, &home, "c", "you").await["ok"], true);

    // Nor can one conversation stop what is another's.
    assert_eq!(stop(&commands, "c", "me").await, json!({"unknown": true}));
    assert_eq!(servers.running.load(Ordering::SeqCst), 2);
    let done = stop(&commands, "a", "me").await;
    assert_eq!(
        done["done"]["text"],
        "Stopped background command a (serve it)."
    );
    assert_eq!(servers.running.load(Ordering::SeqCst), 1);
    let again = stop(&commands, "a", "me").await;
    let text = again["done"]["text"].as_str().unwrap();
    assert!(text.ends_with("a runs (running: none)."), "{text}");

    let whose = json!({"whose": "you"});
    commands
        .call("stop_commands", whose, Value::Null, Stop::default())
        .await;
    assert_eq!(servers.running.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn a_server_that_listens_for_more_than_this_pc_is_ended() {
    let home = Home::new();
    let (servers, commands) = servers(&["127.0.0.1:80", "0.0.0.0:80", "[::]:80"]);
    let done = start(&commands, &home, "a", "me").await;
    let text = done["text"].as_str().unwrap();
    assert!(text.contains("beyond this PC (0.0.0.0, ::), so"), "{text}");
    assert_eq!(done["ok"], false);
    assert_eq!(servers.running.load(Ordering::SeqCst), 0);
}

/// It was said to run, seconds after the user had stopped it.
#[tokio::test]
async fn a_server_that_is_stopped_while_it_starts_ends_and_is_not_said_to_run() {
    let home = Home::new();
    let (silent, commands) = servers(&[]);
    let stop = Stop::default();
    let later = async {
        tokio::time::sleep(Duration::from_millis(400)).await;
        assert_eq!(silent.running.load(Ordering::SeqCst), 1);
        stop.set();
    };
    let started = start_until(&commands, &home, ("a", "me"), stop.clone());
    let both = async { tokio::join!(started, later).0 };

    let said = tokio::time::timeout(Duration::from_secs(4), both).await;

    assert_eq!(said.unwrap(), json!({"stopped": true, "ended": true}));
    assert_eq!(silent.running.load(Ordering::SeqCst), 0);
}

/// What was not seen to end is not said to have ended, however it came to that.
#[tokio::test]
async fn a_server_that_was_not_seen_to_end_is_said_so() {
    const LEFT: &str = "Uncertain: the command ran, but something it started may still be running.";
    let home = Home::new();
    for (listen, end) in [(vec!["0.0.0.0:80"], false), (vec![], true)] {
        let listen = listen.iter().map(|at| at.parse().unwrap()).collect();
        let commands = Commands::new(Arc::new(Servers {
            listen,
            end,
            stay: true,
            ..Servers::default()
        }));
        let done = start(&commands, &home, "a", "me").await;
        assert_eq!(done["text"], LEFT);
        assert_eq!((&done["ok"], &done["acted"]), (&json!(false), &json!(true)));
    }

    let commands = Commands::new(Arc::new(Servers {
        stay: true,
        ..Servers::default()
    }));
    let stop = Stop::default();
    let later = async {
        tokio::time::sleep(Duration::from_millis(100)).await;
        stop.set();
    };
    let started = start_until(&commands, &home, ("a", "me"), stop.clone());
    let said = async { tokio::join!(started, later).0 }.await;
    assert_eq!(said, json!({"stopped": true, "ended": false}));
}

/// Nobody was told of the one, and the other would outlive the program.
#[tokio::test]
async fn neither_a_start_that_is_given_up_nor_the_end_leaves_a_server() {
    let home = Home::new();
    let (silent, commands) = servers(&[]);
    let wait = Duration::from_millis(400);
    let given_up = tokio::time::timeout(wait, start(&commands, &home, "a", "me")).await;
    assert!(given_up.is_err());
    assert!(!silent.asked.lock().unwrap().is_empty());
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert_eq!(silent.running.load(Ordering::SeqCst), 0);

    let (servers, commands) = servers(&["127.0.0.1:80"]);
    start(&commands, &home, "a", "me").await;
    assert_eq!(servers.running.load(Ordering::SeqCst), 1);
    commands.finish().await;
    assert_eq!(servers.running.load(Ordering::SeqCst), 0);
}
