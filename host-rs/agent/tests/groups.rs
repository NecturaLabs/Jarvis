//! Calls of the groups of tools, done by a toolbox that reaches no network.

use std::{
    fs, io,
    net::{IpAddr, SocketAddr},
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
};

use jarvis_agent::{
    groups,
    tool::{Asked, Desk, Done, Failed, How, reported},
};
use jarvis_gate::{Args, Request};
use jarvis_operations::{Front, Operation};
use jarvis_services::{Mode, Place};
use jarvis_settings::folders::Folders;
use jarvis_system::scope::Stop;
use jarvis_toolbox::Toolbox;
use jarvis_tools_web::wire::{Later, Opened, Secure, Wire};
use serde_json::{Value, json};
use tempfile::TempDir;

/// Reaches nobody, and counts who was to be reached.
#[derive(Default)]
struct Nowhere(AtomicUsize);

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

struct Home {
    desk: Desk,
    tools: Vec<Operation>,
    wire: Arc<Nowhere>,
    _folder: TempDir,
}

impl Home {
    fn new(settings: &str) -> Self {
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
        let values = place.settings().unwrap().values;
        let setup =
            jarvis_agent::setup::Setup::of(Front::Ask, Mode::Normal, false, &values, &place, "1");
        let wire = Arc::new(Nowhere::default());
        let here = jarvis_toolbox::Place::here("/nonexistent", Some(Arc::new(|_: &str| {})));
        let desk = Desk {
            toolbox: Arc::new(Toolbox::new(here, wire.clone()).unwrap()),
            place,
            values,
            request: "a".into(),
            stop: Stop::default(),
        };
        Self {
            desk,
            tools: setup.unwrap().tools,
            wire,
            _folder: folder,
        }
    }

    fn call(&self, tool: &str, args: Value, request: &Request) -> Result<Done, Failed> {
        let tool = self.tools.iter().find(|one| one.name == tool).unwrap();
        let groups = groups::all(&self.desk.values, &self.desk.place, "a");
        let group = groups.iter().find(|group| group.has(&tool.name)).unwrap();
        let args: Args = tool.check(&args).unwrap();
        let asked = |args| Asked {
            tool,
            args,
            request,
            desk: &self.desk,
        };
        let bound = group.prepare(&asked(&args))?;
        group.run(&asked(&bound))
    }
}

#[test]
fn the_figures_of_the_pc_are_worded_for_the_model_and_the_user() {
    let home = Home::new("");
    let done = home
        .call("pc_stats", json!({"about": "memory"}), &Request::default())
        .unwrap();
    assert!(done.is_ok && done.text.contains("gigabytes"), "{done:?}");
    assert!(!done.spoken.is_empty());
    // The names of programs are not Jarvis's own words.
    assert_eq!(done.origin, "process");
}

#[test]
fn spotify_says_in_its_own_words_why_it_could_not() {
    let home = Home::new(
        "[spotify]\nclient_id = \"0123456789abcdef0123456789abcdef\"\nplaylist_changes = true\n",
    );
    let failed = home
        .call("spotify_now_playing", json!({}), &Request::default())
        .unwrap_err();
    assert_eq!(failed.how, How::Failed);
    assert!(failed.why.contains("not connected"), "{}", failed.why);
    // Someone else's change to a playlist is refused before Spotify is asked.
    let heard = Request {
        foreign: true,
        delegated: true,
        ..Request::default()
    };
    let change = json!({"change": "add_to_playlist", "playlist": "Tea"});
    let refused = home.call("spotify_library", change, &heard).unwrap_err();
    assert_eq!(refused.how, How::Refused);
    assert!(refused.why.contains("change a playlist"), "{}", refused.why);
    assert_eq!(home.wire.0.load(Ordering::Relaxed), 0);
}

#[test]
fn a_failure_is_worded_by_how_it_came() {
    let home = Home::new("");
    let tool = home
        .tools
        .iter()
        .find(|tool| tool.name == "pc_volume")
        .unwrap();
    let said = |failed: Failed| {
        let it = reported(&failed, tool, &Args::new());
        (it.done.text, it.done.origin, it.event)
    };
    let own = |how| said(Failed::new(how, "it is off"));
    assert_eq!(
        own(How::Failed),
        (
            "Failed: it is off.".into(),
            "tool_status".into(),
            "tool_failed"
        )
    );
    assert_eq!(own(How::Refused).0, "Refused: it is off.");
    assert_eq!(
        own(How::Stopped),
        (
            "Stopped: it is off.".into(),
            "tool_status".into(),
            "tool_stopped"
        )
    );
    assert!(
        own(How::Uncertain)
            .0
            .starts_with("Uncertain: it may or may not have gone through")
    );
    // What a fault of Jarvis says is for the log alone.
    assert!(!own(How::Broken).0.contains("it is off"));
    let theirs = said(Failed::new(How::Failed, "no <b>").said_by("spotify", "Go on."));
    assert_eq!(
        theirs,
        ("Failed: no <b>".into(), "spotify".into(), "tool_failed")
    );
}
