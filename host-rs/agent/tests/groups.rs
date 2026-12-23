//! Calls of the groups of tools, done by a toolbox that reaches no network.

mod home;

use std::{
    sync::{Arc, atomic::Ordering},
    time::{Duration, Instant},
};

use home::{Home, Nowhere};
use jarvis_agent::{
    groups,
    tool::{Asked, Desk, Done, Failed, Given, How, Moment, Once, reported},
};
use jarvis_gate::{Args, Request};
use jarvis_operations::Operation;
use jarvis_services::Mode;
use serde_json::{Value, json};

struct Tools {
    desk: Desk,
    tools: Vec<Operation>,
    wire: Arc<Nowhere>,
    _home: Home,
}

impl Tools {
    fn new(settings: &str) -> Self {
        let home = Home::new(settings);
        let wire = Arc::new(Nowhere::default());
        Self {
            desk: home.desk(wire.clone()),
            tools: home.setup(Mode::Normal, false).unwrap().tools,
            wire,
            _home: home,
        }
    }

    fn call(&self, tool: &str, args: Value, request: Request) -> Result<Done, Failed> {
        let tool = self.tools.iter().find(|one| one.name == tool).unwrap();
        let groups = groups::all(&self.desk.values, &self.desk.place, "a");
        let group = groups.iter().find(|group| group.has(&tool.name)).unwrap();
        let moment = moment(request);
        let args: Args = tool.check(&args).unwrap();
        let asked = |args| Asked {
            tool,
            args,
            moment: &moment,
            desk: &self.desk,
        };
        let bound = group.prepare(&asked(&args))?;
        group.run(&asked(&bound))
    }
}

fn moment(request: Request) -> Moment {
    Moment {
        request: Arc::new(request),
        is_contained: false,
        heard: "".into(),
        message: 1,
        beside: 1,
        has_acted: false,
        until: Instant::now() + Duration::from_secs(60),
        given: Arc::new(Given::default()),
        once: Arc::new(Once::default()),
    }
}

#[test]
fn the_figures_of_the_pc_are_worded_for_the_model_and_the_user() {
    let home = Tools::new("");
    let done = home
        .call("pc_stats", json!({"about": "memory"}), Request::default())
        .unwrap();
    assert!(done.is_ok && done.text.contains("gigabytes"), "{done:?}");
    assert!(!done.spoken.is_empty());
    // The names of programs are not Jarvis's own words.
    assert_eq!(done.origin, "process");
}

#[test]
fn spotify_says_in_its_own_words_why_it_could_not() {
    let home = Tools::new(
        "[spotify]\nclient_id = \"0123456789abcdef0123456789abcdef\"\nplaylist_changes = true\n",
    );
    let failed = home
        .call("spotify_now_playing", json!({}), Request::default())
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
    let refused = home.call("spotify_library", change, heard).unwrap_err();
    assert_eq!(refused.how, How::Refused);
    assert!(refused.why.contains("change a playlist"), "{}", refused.why);
    assert_eq!(home.wire.0.load(Ordering::Relaxed), 0);
}

#[test]
fn a_failure_is_worded_by_how_it_came() {
    let said = |failed: Failed| {
        let it = reported(&failed, "set the volume.");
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
            .starts_with("Uncertain: it may or may not have gone through (set the volume)")
    );
    // What a fault of Jarvis says is for the log alone.
    assert!(!own(How::Broken).0.contains("it is off"));
    let theirs = said(Failed::new(How::Failed, "no <b>").said_by("spotify", "Go on."));
    assert_eq!(
        theirs,
        ("Failed: no <b>".into(), "spotify".into(), "tool_failed")
    );
}

#[test]
fn what_is_refused_once_runs_when_it_is_asked_for_again() {
    let first = moment(Request::default());
    let later = Moment {
        message: 2,
        ..first.clone()
    };
    assert!(first.refuses_once("a") && first.refuses_once("a"));
    assert!(!later.refuses_once("a") && later.refuses_once("b"));
    assert!(!first.once.was_told("empty") && later.once.was_told("empty"));
}

#[test]
fn a_request_heard_in_the_sandbox_counts_as_the_users_there_alone() {
    let heard = moment(Request {
        foreign: true,
        ..Request::default()
    });
    let there = Moment {
        is_contained: true,
        heard: "Speak French.".into(),
        ..heard.clone()
    };
    assert!(!heard.is_the_users() && there.is_the_users());
    assert_eq!(
        [heard.asking_words(), there.asking_words()],
        ["", "Speak French."]
    );
}
