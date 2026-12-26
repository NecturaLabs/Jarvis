//! The browser of a request in Jarvis Web: what the user builds is tried in it, and the web is only read.

mod home;

use std::{
    fs,
    path::Path,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use home::{Home, Nowhere};
use jarvis_agent::{
    groups::{self, OfWeb},
    tool::{Asked, Desk, Done, Failed, Given, Group, How, Moment, Once},
};
use jarvis_gate::{Args, Request};
use jarvis_operations::{Ask, Front, Operation, There, offered};
use serde_json::{Value, json};

const SITE: &str = "https://birds.example/";
/// Where the user of these tests may not go.
const SHUT: &str = "next.example";

struct Web {
    groups: Vec<Box<dyn Group>>,
    desk: Desk,
    tools: Vec<Operation>,
    /// The addresses that the server was asked about.
    asked: Arc<Mutex<Vec<String>>>,
    _home: Home,
}

impl Web {
    fn new() -> Self {
        let mut home = Home::new("[browser]\nidle_close_s = 30\n");
        let programs = home.folder.path().join("programs");
        fs::create_dir_all(&programs).unwrap();
        std::os::unix::fs::symlink("/usr/bin/false", programs.join("agent-browser")).unwrap();
        home.place.search = programs.into();
        let desk = home.desk(Arc::new(Nowhere::default()));
        let there = There {
            browser: true,
            workspace: Some("/workspace".into()),
            only_workspace: true,
            web_shell_s: 300,
            ..There::default()
        };
        let tools = offered(&Ask::of(Front::Web, false, &desk.values, &there)).unwrap();
        let asked = Arc::<Mutex<Vec<String>>>::default();
        let heard = asked.clone();
        let leaves = move |addresses: &[String]| {
            heard.lock().unwrap().extend_from_slice(addresses);
            let why = |address: &String| match address.contains(SHUT) {
                true => "Not for this account.".to_owned(),
                false => String::new(),
            };
            addresses.iter().map(why).collect()
        };
        let reader = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/script/reader.py");
        let web = OfWeb {
            record: json!({}),
            leaves: Arc::new(leaves),
            reader: vec![reader.display().to_string()],
            packages: "/nonexistent".into(),
        };
        let relay: groups::Relay = Arc::new(|_, _| None);
        let (groups, _) = groups::of_web(&desk.values, &home.place, web, relay);
        Self {
            groups,
            desk,
            tools,
            asked,
            _home: home,
        }
    }

    fn group(&self, tool: &str) -> &dyn Group {
        let group = self.groups.iter().find(|group| group.has(tool));
        &**group.unwrap()
    }

    fn with<T>(&self, tool: &str, args: &Args, does: impl FnOnce(&Asked<'_>) -> T) -> T {
        let request = Request {
            words: vec![format!("Look at {SITE} and {SITE}check.")],
            ..Request::default()
        };
        let moment = Moment {
            request: Arc::new(request),
            is_contained: false,
            heard: "".into(),
            message: 1,
            beside: 1,
            has_acted: false,
            until: Instant::now() + Duration::from_secs(60),
            given: Arc::new(Given::default()),
            once: Arc::new(Once::default()),
        };
        does(&Asked {
            tool: self.tools.iter().find(|one| one.name == tool).unwrap(),
            args,
            moment: &moment,
            desk: &self.desk,
        })
    }

    fn bound(&self, tool: &str, args: &Value) -> Result<Args, Failed> {
        let offered = self.tools.iter().find(|one| one.name == tool).unwrap();
        let args = offered.check(args).unwrap();
        self.with(tool, &args, |asked| self.group(tool).prepare(asked))
    }

    fn run(&self, tool: &str, bound: &Args) -> Result<Done, Failed> {
        self.with(tool, bound, |asked| self.group(tool).run(asked))
    }

    fn call(&self, tool: &str, args: &Value) -> Result<Done, Failed> {
        self.run(tool, &self.bound(tool, args)?)
    }

    fn act(&self, args: &Value) -> Result<Done, Failed> {
        self.call("browser_act", args)
    }

    fn preview(&self, path: &str) -> Done {
        self.call("browser_preview", &json!({"path": path}))
            .unwrap()
    }
}

/// The reference that a page gives this element.
fn reference(page: &Done, element: &str) -> String {
    let line = page.text.lines().find(|line| line.contains(element));
    let line = line.unwrap_or_else(|| panic!("no {element} in {}", page.text));
    line[1..line.find(']').unwrap()].into()
}

#[test]
fn an_action_in_a_preview_is_measured() {
    let web = Web::new();
    let page = web.preview("site");
    let observed = page.observed.as_deref().unwrap();
    assert_eq!(observed.build, "ab".repeat(32));
    assert!(!observed.has_errors && observed.check.is_empty() && observed.initial.is_empty());
    assert_eq!(observed.viewport, (390, 844));
    assert!(page.is_ok && !page.has_acted);
    let head = "Private static preview /index.html: Tides";
    assert!(page.text.starts_with("Output manifest abababababab. {"));
    assert!(page.text.contains(head), "{}", page.text);

    let wheel = |dy: i64, expect: &str| json!({"action": "wheel", "dy": dy, "expect": expect});
    let down = web.act(&wheel(400, "down")).unwrap();
    assert!(down.is_ok && down.has_acted, "{down:?}");
    assert!(
        down.note.starts_with("Measured down: passed."),
        "{}",
        down.note
    );
    let first = down.observed.unwrap();
    assert_eq!((&*first.check, first.initial.len()), ("down", 64));
    let wrong = web.act(&wheel(-100, "down")).unwrap();
    assert!(!wrong.is_ok && wrong.has_acted);
    assert!(
        wrong.note.starts_with("Measured down: failed."),
        "{}",
        wrong.note
    );
    assert_ne!(first.initial, wrong.observed.unwrap().initial);
    // A look moves nothing.
    let look = json!({"action": "observe", "expect": "stationary"});
    assert!(web.act(&look).unwrap().is_ok);
    for wrong in [json!({"action": "wheel"}), json!({"action": "key"})] {
        let why = web.act(&wrong).unwrap_err().why;
        assert_eq!(
            why,
            "Give one preview action and only its required arguments."
        );
    }
}

#[test]
fn a_reference_and_an_action_are_good_for_the_view_they_were_meant_for() {
    let web = Web::new();
    let page = web.preview("site");
    let button = json!({"element": reference(&page, "button")});
    let pressed = web.act(&button).unwrap();
    assert!(pressed.has_acted);
    // The page is the same, and its elements have other references.
    let old = web.act(&button).unwrap_err();
    assert_eq!(old.why, "This reference expired. Use the latest preview.");
    let button = json!({"element": reference(&pressed, "button")});
    let bound = web.bound("browser_act", &button).unwrap();
    let wheel = json!({"action": "wheel", "dy": 1});
    let wheel = web.bound("browser_act", &wheel).unwrap();
    web.run("browser_act", &bound).unwrap();
    for late in [bound, wheel] {
        let why = web.run("browser_act", &late).unwrap_err().why;
        assert_eq!(why, "The preview changed. Use the latest view.");
    }
}

#[test]
fn what_is_built_is_shown_to_the_model_alone() {
    let web = Web::new();
    web.preview("site");
    let shot = web.call("browser_screenshot", &json!({"part": 1})).unwrap();
    assert_eq!(shot.text, "Private preview capture 1.");
    assert_eq!((shot.picture, shot.looks.len()), (None, 1));
    // The address of the preview's server is nobody's, and it was asked about nowhere.
    assert!(web.asked.lock().unwrap().is_empty());
    let field = json!({"element": reference(&web.preview("site"), "Name"), "text": "[preview]"});
    let typed = web.act(&field).unwrap();
    assert!(!typed.text.contains("127.0.0.1"), "{}", typed.text);

    web.call("browser_open", &json!({"url": SITE})).unwrap();
    let shot = web.call("browser_screenshot", &json!({"part": 1})).unwrap();
    assert!(shot.picture.is_some());
}

#[test]
fn a_preview_that_closed_by_itself_is_opened_again_for_a_look() {
    let web = Web::new();
    web.preview("idle/one");
    let scrolls = json!({"action": "wheel", "dy": 4});
    // Nothing is done in one that is opened again, which might not be as it was.
    assert_eq!(web.act(&scrolls).unwrap_err().why, "Open a fresh preview.");
    web.preview("idle/two");
    assert!(web.act(&json!({"action": "observe"})).unwrap().is_ok);
    web.preview("idle/three");
    assert!(
        web.call("browser_screenshot", &json!({"part": 1}))
            .unwrap()
            .is_ok
    );
}

#[test]
fn an_app_that_a_command_serves_is_named_by_its_command() {
    let web = Web::new();
    let app = json!({"task": "b1", "path": "/idle/login"});
    let page = web.call("browser_preview", &app).unwrap();
    let head = "Private preview of b1, /index.html: Tides";
    assert!(page.is_ok && page.text.contains(head), "{}", page.text);
    // One that closed by itself is that of the command again, no folder.
    let look = web.act(&json!({"action": "observe"})).unwrap();
    assert!(look.text.contains(head), "{}", look.text);
    let folder = web.preview("site");
    assert!(folder.text.contains("Private static preview"));
    let none = web.call("browser_preview", &json!({})).unwrap_err();
    assert_eq!(
        none.why,
        "Give the path of a page, or the task that serves one."
    );
}

#[test]
fn an_input_whose_result_cannot_be_checked_is_uncertain() {
    let web = Web::new();
    web.preview("blind");
    let wheel = json!({"action": "wheel", "dy": 4});
    let lost = web.act(&wheel).unwrap_err();
    assert_eq!(
        (lost.how, &*lost.why),
        (
            How::Uncertain,
            "The input was sent but the result could not be checked."
        )
    );
    // The preview is closed, and nothing is sent again.
    assert_eq!(web.act(&wheel).unwrap_err().how, How::Refused);
}

#[test]
fn what_is_measured_of_a_preview_does_not_say_a_password() {
    let web = Web::new();
    let password = "correct-horse";
    let field = reference(&web.preview("site"), "Secret");
    let typed = web
        .act(&json!({"element": field, "text": password}))
        .unwrap();
    assert!(typed.text.contains("INPUT [password]"), "{}", typed.text);
    assert!(!format!("{typed:?}").contains(password));
}

#[test]
fn a_preview_with_a_part_missing_is_told_and_closed() {
    let web = Web::new();
    let page = web.preview("half");
    assert!(!page.is_ok);
    assert_eq!(
        page.note,
        "A preview asset or response was missing. Check the build and reopen it."
    );
    let act = web.act(&json!({"action": "wheel", "dy": 4})).unwrap_err();
    assert_eq!(act.how, How::Refused);
}

#[test]
fn the_web_is_read_where_the_server_lets_the_user_go_and_never_clicked() {
    let web = Web::new();
    let open = |url: &str| web.call("browser_open", &json!({"url": url}));
    let page = open(SITE).unwrap();
    // The site that the call itself names is judged with the call.
    assert!(web.asked.lock().unwrap().is_empty());
    let button = json!({"element": reference(&page, "button")});
    let clicked = web.act(&button).unwrap_err();
    assert_eq!(clicked.how, How::Refused);
    assert!(
        clicked
            .why
            .contains("only allowed on a local browser_preview page"),
        "{}",
        clicked.why
    );

    let check = open(&format!("{SITE}check")).unwrap_err();
    assert_eq!(&*check.origin, "web");
    assert!(check.why.contains("browser challenge"), "{}", check.why);
    // Neither the address that led to the screen nor the screen's own is opened again, also when the site
    // would show a page by now.
    for path in ["sent", "sent", "bay/check"] {
        let sent = open(&format!("{SITE}{path}")).unwrap_err();
        assert!(
            sent.why.contains("browser challenge"),
            "{path}: {}",
            sent.why
        );
    }

    // A link leads where the call did not say, so the server is asked, and nothing stays open.
    let page = open(SITE).unwrap();
    let link = json!({"link": reference(&page, "link")});
    let followed = web.call("browser_open", &link).unwrap_err();
    assert_eq!(
        (followed.how, &*followed.why, followed.category),
        (How::Refused, "Not for this account.", "blocked")
    );
    assert!(web.asked.lock().unwrap()[0].contains(SHUT));
    let on = web.call("browser_open", &json!({})).unwrap_err();
    assert!(on.why.contains("nothing to read on"), "{}", on.why);
}
