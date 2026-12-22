//! `run_command`: what its sandbox is told to show, and what is said of it. Nothing is run here.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    env,
    ffi::{OsStr, OsString},
    fs,
    os::{
        fd::AsRawFd as _,
        unix::{
            ffi::OsStrExt as _,
            fs::{PermissionsExt as _, symlink},
        },
    },
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
};

use jarvis_system::{
    folder::Private,
    scope::{Job, Later, Ran, Runner, Stop, Trouble},
};
use jarvis_tools_pc::commands::Commands;
use serde_json::{Value, json};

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
        let setting = json!({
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
            "timeout_s": 20.0,
            "memory_max_mib": 256,
            "cpu_percent": 100,
            "tasks_max": 16,
            "room": 1000,
        });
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
