//! A home that was made up for a test, with nobody to reach outside of it.
#![allow(dead_code, reason = "no test needs all of it")]

use std::{
    env, fs, io,
    net::{IpAddr, SocketAddr},
    path::{Path, PathBuf},
    process::Command,
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
};

use jarvis_agent::{
    setup::Setup,
    start::{Asked, Before},
    tool::Desk,
};
use jarvis_operations::{Ask, Channel, Front, Operation, There, Voice, offered, pc};
use jarvis_services::{Mode, Place};
use jarvis_settings::folders::Folders;
use jarvis_system::scope::{Runner, Stop, Systemd};
use jarvis_toolbox::Toolbox;
use jarvis_tools_web::wire::{Later, Opened, Secure, Wire};
use serde_json::{Map, Value, json};
use tempfile::TempDir;

/// Reaches nobody, and counts who was to be reached.
#[derive(Default)]
pub struct Nowhere(pub AtomicUsize);

impl Wire for Nowhere {
    fn resolve<'a>(&'a self, _: &'a str, _: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        self.0.fetch_add(1, Ordering::Relaxed);
        Box::pin(async { Err(io::ErrorKind::HostUnreachable.into()) })
    }

    fn open<'a>(&'a self, _: SocketAddr, _: Option<Secure<'a>>) -> Later<'a, io::Result<Opened>> {
        self.0.fetch_add(1, Ordering::Relaxed);
        Box::pin(async { Err(io::ErrorKind::HostUnreachable.into()) })
    }
}

pub struct Home {
    pub place: Place,
    pub folder: TempDir,
}

/// The settings of a mode, and every tool that a chat on this computer can have in it.
pub fn of_chat(mode: Mode, home: &Home) -> (Map<String, Value>, Vec<Operation>) {
    let values = home.setup(mode, false).unwrap().values;
    let boundary = pc::boundary(&values, &home.place, true).unwrap();
    let there = There::of_pc(&values, &home.place, &boundary).unwrap();
    let ask = Ask::of_channel(Channel::Chat, mode == Mode::Coding, &values, &there);
    let tools = offered(&ask).unwrap();
    (values, tools)
}

/// The home folder of this test, run once more in a process of its own: a search finds the sessions by
/// what the environment says. None in the first one.
pub fn in_a_home_of_its_own(test: &str) -> Option<PathBuf> {
    const MARK: &str = "JARVIS_TEST_HOME";
    if let Some(home) = env::var_os(MARK) {
        return Some(home.into());
    }
    let home = tempfile::tempdir().unwrap();
    let mut again = Command::new(env::current_exe().unwrap());
    again.args(["--exact", test]).env(MARK, home.path());
    again.env("HOME", home.path());
    for name in ["XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"] {
        again.env_remove(name);
    }
    let ended = again.output().unwrap();
    let said = String::from_utf8_lossy(&ended.stdout);
    assert!(
        ended.status.success() && said.contains("1 passed"),
        "{said}"
    );
    None
}

impl Home {
    pub fn new(settings: &str) -> Self {
        let folder = tempfile::tempdir().unwrap();
        let folders = Folders {
            home: folder.path().into(),
            config: folder.path().join("config"),
            state: folder.path().join("state"),
            data: folder.path().join("data"),
        };
        let place = Place::new(&folders, false, Path::new("/usr/bin/python3")).unwrap();
        fs::create_dir_all(&place.config).unwrap();
        fs::create_dir_all(&place.state).unwrap();
        fs::write(Path::new(&place.config).join("config.toml"), settings).unwrap();
        Self { place, folder }
    }

    pub fn setup(&self, mode: Mode, stays: bool) -> Result<Setup, String> {
        let settings = self.place.settings().unwrap().values;
        Setup::of(
            Front::Ask,
            mode,
            stays,
            &settings,
            &self.place,
            "1.2.3",
            &Voice::default(),
        )
    }

    pub fn start(&self, language: &str) -> Value {
        let setup = self.setup(Mode::Normal, false).unwrap();
        let before = Before {
            groups: vec!["music".into()],
            budget: 500,
            cost: 700,
            ratio: 1.5,
            ..Before::default()
        };
        let owner = &setup.values["owner"];
        let asked = Asked {
            request: "a",
            session: None,
            parts: vec![json!({"text": "When is high tide?", "origin": "user"})],
            pictures: Vec::new(),
            instructions: setup.instructions(&self.place, "2026-01-02".parse().unwrap(), owner),
            language,
            is_heard: false,
            seconds: 0.2,
            thinking: setup.limits.thinking.as_ref(),
        };
        setup.start(&before, asked)
    }

    pub fn desk(&self, wire: Arc<dyn Wire>) -> Desk {
        self.desk_with(wire, Arc::new(Systemd))
    }

    /// The same with what runs commands in the place of systemd.
    pub fn desk_with(&self, wire: Arc<dyn Wire>, runner: Arc<dyn Runner>) -> Desk {
        let here = jarvis_toolbox::Place::here("/nonexistent", Some(Arc::new(|_: &str| {})));
        let here = jarvis_toolbox::Place { runner, ..here };
        let setup = self.setup(Mode::Normal, false).unwrap();
        Desk {
            toolbox: Arc::new(Toolbox::new(here, wire).unwrap()),
            place: self.place.clone(),
            values: setup.values,
            limits: setup.limits,
            channel: Front::Ask.channel(),
            is_service: false,
            offered: setup.tools.iter().map(|tool| tool.name.clone()).collect(),
            version: "1.2.3".into(),
            session: "a".into(),
            request: "a".into(),
            stop: Stop::default(),
        }
    }
}
