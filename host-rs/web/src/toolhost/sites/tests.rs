use anyhow::Result;

use super::*;
use crate::toolhost::record::tests::{Turn, args};

const WHICH: &str = SAID.at("which").words();
const NOT_ASKED: &str = SAID.at("not_asked").words();

fn site(id: &str, title: &str, path: &str) -> Value {
    json!({
        "id": id.repeat(32), "title": title, "path": path, "url": format!("/s/{path}/"),
        "revision": 1,
    })
}

fn bay() -> Value {
    site("a", "Lantern bay", "bay")
}

fn tides() -> Value {
    let mut tides = site("b", "Tide tables", "tides");
    tides["revision"] = 4.into();
    tides
}

/// A request about a site, after the check of its words.
struct Asks {
    words: &'static str,
    rows: Vec<Value>,
    link: &'static str,
    label: &'static str,
    went_on: bool,
    looked_at: &'static str,
    task: Vec<(&'static str, &'static str)>,
}

impl Asks {
    fn of(words: &'static str) -> Self {
        Self {
            words,
            rows: vec![bay(), tides()],
            link: "/s/bay/",
            label: "CHANGE",
            went_on: false,
            looked_at: "",
            task: vec![("site_meant", "unnamed"), ("site_words", "it")],
        }
    }

    fn with(mut self, name: &'static str, value: &'static str) -> Self {
        self.task.push((name, value));
        self
    }

    fn among(mut self, rows: &[Value]) -> Self {
        self.rows = rows.to_vec();
        self
    }

    /// What is staged for the site that the model chose.
    fn stages(self, action: &'static str, row: &Value) -> Result<Value, String> {
        let mut turn = Turn::new(&[]).map_err(|error| error.to_string())?;
        turn.label = self.label;
        if !self.looked_at.is_empty() {
            turn.preview(self.looked_at, "a").map_err(|no| no.text)?;
        }
        let mut sites = Sites::new(self.rows, self.link.into(), self.went_on);
        let task = &mut turn.record.work.task;
        for (name, value) in [
            ("site", action),
            ("scope", self.label),
            ("words", self.words),
        ] {
            task.set(name, value);
        }
        self.task
            .iter()
            .for_each(|(name, value)| task.set(name, *value));
        run(
            &mut sites,
            &mut turn,
            json!({"action": of_tool(action), "site": row["id"], "title": "New"}),
        )?;
        sites
            .finished(&turn.record)
            .ok_or_else(|| "it is not finished".into())
    }
}

/// What the tool calls an action of the server.
fn of_tool(action: &str) -> &str {
    if action == "build" { "update" } else { action }
}

fn run(sites: &mut Sites, turn: &mut Turn, given: Value) -> Result<Done, String> {
    let (mut ask, request) = (turn.scoped(), turn.request.clone());
    let done = sites.change(&mut turn.record, &args(given), &request, &mut ask);
    done.map_err(|no| no.text.into_owned())
}

fn refused(done: Result<Value, String>) -> String {
    done.err().unwrap_or_default()
}

fn set(turn: &mut Turn, task: &[(&str, &str)]) {
    let of = &mut turn.record.work.task;
    task.iter().for_each(|(name, value)| of.set(name, *value));
}

#[test]
fn sites_are_listed_and_changed_by_what_they_are_called() -> Result<()> {
    let (mut turn, row) = (Turn::new(&[])?, bay());
    let mut sites = Sites::new(vec![row.clone(), tides()], String::new(), false);
    let list = sites.list();
    assert_eq!(
        (list.text, &*list.origin),
        (json!([row, tides()]).to_string(), "file")
    );
    // An earlier reply may say otherwise.
    let lists = |rows: &[Value]| Sites::new(rows.to_vec(), String::new(), false).list().text;
    assert_eq!(lists(&[]), SAID.at("none_hosted").words());
    let mut expired = row.clone();
    expired["live"] = false.into();
    let told = lists(&[expired]);
    assert!(told.ends_with(SAID.at("only_live").words()), "{told}");
    let mut stops = |name: &str, sites: &mut Sites| {
        sites
            .rows
            .iter_mut()
            .for_each(|row| row["visibility"] = "private".into());
        run(sites, &mut turn, json!({"action": "stop", "site": name}))?;
        Ok::<_, String>(sites.finished(&turn.record).unwrap_or_default()["id"].clone())
    };
    let id = field(&row, "id").to_owned();
    for name in [
        &*id,
        "bay",
        "bay/",
        "/workspace/bay",
        "lantern BAY",
        " Lantern bay ",
        "/s/bay/",
    ] {
        assert_eq!(stops(name, &mut sites), Ok(row["id"].clone()), "{name}");
    }
    let none = SAID.at("no_such_site").words();
    for name in ["harbour", "ba", &"c".repeat(32), "..", "/", "/workspace"] {
        assert_eq!(stops(name, &mut sites), Err(none.to_owned()), "{name}");
    }
    sites.rows[1]["title"] = "Lantern Bay".into();
    let several = SAID.at("several").words();
    assert_eq!(stops("Lantern bay", &mut sites), Err(several.to_owned()));
    assert_eq!(stops("tides", &mut sites), Ok(tides()["id"].clone()));
    let mut sites = Sites::new(vec![row.clone()], String::new(), false);
    // Without an ID it is a page that is not hosted yet.
    for action in ["public", "private", "rename"] {
        let given = json!({"action": action, "folder": "artifacts/research/tides.html"});
        let why = run(&mut sites, &mut turn, given);
        assert!(
            why.is_err_and(|why| why.contains("action=publish")),
            "{action}"
        );
    }
    let page = json!({"action": "publish", "folder": "artifacts/research/tides.html"});
    let why = run(&mut sites, &mut turn, page);
    assert!(why.is_err_and(|why| why.contains("copy the page there as index.html")));
    let words = "Rename Lantern bay to Spring.";
    set(
        &mut turn,
        &[("words", words), ("scope", "CHANGE"), ("site", "rename")],
    );
    let change = json!({"action": "rename", "site": row["id"]});
    let untitled = run(&mut sites, &mut turn, change.clone());
    assert!(untitled.is_err_and(|why| why.contains("title")));
    let mut titled = change;
    titled["title"] = "Spring".into();
    turn.request.foreign = true;
    let foreign = run(&mut sites, &mut turn, titled.clone());
    assert!(foreign.is_err_and(|why| why.contains("direct user")));
    turn.request.foreign = false;
    assert!(run(&mut sites, &mut turn, titled.clone()).is_ok());
    let plan = json!({"action": "rename", "title": "Spring", "id": row["id"], "revision": 1});
    assert_eq!(sites.finished(&turn.record), Some(plan));
    Ok(())
}

#[test]
fn a_follow_up_means_the_site_that_the_chat_delivered() {
    for action in ["public", "private", "stop", "rename", "rollback", "resume"] {
        let staged = Asks::of("Do that to it.").stages(action, &bay());
        assert_eq!(
            staged.map(|plan| plan["id"].clone()),
            Ok(bay()["id"].clone()),
            "{action}"
        );
        assert_eq!(
            refused(Asks::of("Do that to it.").stages(action, &tides())),
            WHICH
        );
    }
}

#[test]
fn words_for_another_site_never_mean_the_one_of_the_chat() {
    for (words, meant, rows) in [
        (
            "Take my recipe page offline.",
            "named",
            vec![bay(), tides()],
        ),
        ("Take my recipe page offline.", "named", vec![bay()]),
        ("Stop the other one.", "named", vec![bay(), tides()]),
        ("Stop Tide tables.", "named", vec![bay(), tides()]),
        ("Stop Tide tables.", "unnamed", vec![bay(), tides()]), // also when the check did not say so
        (
            "Stop Lantern bay and tides.",
            "unnamed",
            vec![bay(), tides()],
        ),
        ("Stop Lantern bays.", "named", vec![bay()]),
        ("Stop archive/bay.", "named", vec![bay()]),
        ("Stop it.", "", vec![bay()]), // the check does not say whether one is named
    ] {
        let asks = Asks::of(words).with("site_meant", meant).among(&rows);
        assert_eq!(refused(asks.stages("stop", &bay())), WHICH, "{words}");
    }
}

#[test]
fn an_ordinary_word_in_the_request_names_no_site() {
    for (words, said, action, path) in [
        ("Take the site offline.", "the site", "stop", "site"),
        ("Make it public.", "it", "public", "public"),
        ("Make public.", "", "public", "public"),
    ] {
        let other = site("b", "Tide tables", path);
        let rows = [bay(), other.clone()];
        let asks = Asks::of(words).with("site_words", said).among(&rows);
        assert_eq!(refused(asks.stages(action, &other)), WHICH, "{words}");
        // An answer may be a name and nothing else.
        let answers = Asks::of("Tide tables").with("site_words", "").among(&rows);
        let answers = answers.with("constraints", "Take my site offline.");
        assert!(answers.stages("stop", &other).is_ok());
    }
}

#[test]
fn a_site_is_named_by_its_id_title_address_or_folder() {
    for (words, path, is_named) in [
        ("Take my recipe site offline.", "site", false),
        ("Take the site in /workspace/site offline.", "site", true),
        ("Take ./site offline.", "site", true),
        ("Take site/ offline.", "site", true),
        ("Take harbour-lights offline.", "harbour-lights", true),
        ("Take pages/tides offline.", "pages/tides", true),
        ("Take /workspace/pages/tides offline.", "pages/tides", true),
        (
            "Take bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb offline.",
            "site",
            true,
        ),
        ("Take TIDE TABLES offline.", "site", true),
        (
            "Take https://jarvis.example/s/tides/ offline.",
            "site",
            true,
        ),
        (
            "Take https://jarvis.example/s/tides/2 offline.",
            "site",
            false,
        ),
    ] {
        let mut other = site("b", "Tide tables", path);
        other["url"] = "https://jarvis.example/s/tides/".into();
        let asks = Asks::of(words)
            .with("site_meant", "named")
            .among(&[bay(), other.clone()]);
        let staged = asks.stages("stop", &other);
        assert_eq!(staged.is_ok(), is_named, "{words}");
        assert!(is_named || refused(staged) == WHICH);
    }
}

#[test]
fn only_the_site_that_everybody_should_see_is_opened() {
    let asks = || Asks::of("Make it public.");
    let looked = |at| Asks {
        looked_at: at,
        ..asks()
    };
    assert!(looked("bay/index.html").stages("public", &bay()).is_ok());
    let named = Asks::of("Make Lantern bay public.").with("site_meant", "named");
    assert!(named.stages("public", &bay()).is_ok());
    let since = || {
        let went_on = Asks {
            went_on: true,
            ..asks()
        };
        [went_on, looked("ferries")]
    };
    for asks in since() {
        assert_eq!(refused(asks.stages("public", &bay())), WHICH);
    }
    for asks in since() {
        assert!(asks.stages("stop", &bay()).is_ok());
    }
}

#[test]
fn words_that_the_user_never_said_let_no_site_be_meant() {
    assert_eq!(
        refused(Asks::of("What is \"take it offline\"?").stages("stop", &bay())),
        WHICH
    );
    for said in ["it", "\"it\""] {
        let asks = Asks::of("Take it offline.").with("site_words", said);
        assert!(asks.stages("stop", &bay()).is_ok());
    }
    for said in ["Lantern bay", ""] {
        let asks = Asks::of("Stop the ferry one.").with("site_words", said);
        assert_eq!(refused(asks.stages("stop", &bay())), WHICH);
    }
}

#[test]
fn what_a_request_goes_on_with_names_its_site() {
    let before = "Take Tide tables offline.";
    let goes_on = || {
        Asks::of("Go on.")
            .with("site_words", "Go on")
            .with("constraints", before)
    };
    assert_eq!(
        goes_on()
            .stages("stop", &tides())
            .map(|plan| plan["revision"].clone()),
        Ok(4.into())
    );
    assert_eq!(refused(goes_on().stages("stop", &bay())), WHICH);
    let other = Asks::of("No, Gardenia.")
        .with("constraints", before)
        .with("site_meant", "named");
    assert_eq!(refused(other.stages("stop", &tides())), WHICH);
    // The answer to "Which site?" names it, whatever the question's request said.
    let answer = Asks::of("Tide tables").with("constraints", "Take my site offline.");
    assert!(answer.stages("stop", &tides()).is_ok());
}

#[test]
fn the_only_site_needs_no_name_unless_it_would_be_opened_to_everyone() {
    let asks = |rows: &[Value], link| Asks {
        link,
        ..Asks::of("Do it to my site.")
            .with("site_words", "my site")
            .among(rows)
    };
    for action in ["stop", "private", "rename"] {
        assert!(
            asks(&[bay()], "").stages(action, &bay()).is_ok(),
            "{action}"
        );
    }
    for (action, rows, link) in [
        ("public", vec![bay()], ""), // the words may mean what the chat has not hosted
        ("stop", vec![bay(), tides()], ""),
        ("stop", vec![bay()], "/s/gone/"), // the chat's own site is not there any more
    ] {
        assert_eq!(
            refused(asks(&rows, link).stages(action, &bay())),
            WHICH,
            "{action}"
        );
    }
}

#[test]
fn a_change_of_a_site_needs_its_own_words_and_no_right_to_change_files() {
    let asks = |label| Asks {
        label,
        ..Asks::of("Take it offline.")
    };
    assert!(asks("COMMAND").stages("stop", &bay()).is_ok());
    for (label, action) in [("READ", "stop"), ("PREFERENCE", "stop"), ("READ", "rename")] {
        assert_eq!(
            refused(asks(label).stages(action, &bay())),
            NOT_ASKED,
            "{label}"
        );
    }
    let unknown = refused(asks(UNFINISHED).stages("stop", &bay()));
    assert!(unknown.contains("could not check"));
    let other = asks("CHANGE").with("site", "rename");
    assert_eq!(refused(other.stages("stop", &bay())), NOT_ASKED);
}

#[test]
fn a_build_that_others_see_is_of_the_files_that_were_there() -> Result<()> {
    let mut turn = Turn::new(&[("demo/index.html", "one")])?;
    let row = site("a", "Garden", "demo");
    let mut sites = Sites::new(vec![row.clone()], String::new(), false);
    let task = [
        ("words", "Update Garden."),
        ("scope", "CHANGE"),
        ("site", "build"),
    ];
    set(&mut turn, &task);
    let build = json!({"action": "update", "site": row["id"], "ttl_hours": 5});
    let mut other = build.clone();
    other["folder"] = "other".into();
    let elsewhere = run(&mut sites, &mut turn, other);
    assert!(elsewhere.is_err_and(|why| why.contains("own output")));
    // Words that ask for nothing of the kind change nothing that others see.
    let label = turn.label;
    for (read, wanted) in [("READ", "build"), (label, "none")] {
        turn.label = read;
        set(
            &mut turn,
            &[("words", "What does Garden show?"), ("site", wanted)],
        );
        let refused = run(&mut sites, &mut turn, build.clone());
        assert_eq!(refused.unwrap_err(), NOT_ASKED, "{read} {wanted}");
    }
    turn.label = label;
    set(&mut turn, &task);
    run(&mut sites, &mut turn, build.clone()).unwrap();
    let plan = sites.finished(&turn.record).unwrap_or_default();
    assert_eq!(
        (&plan["revision"], &plan["ttl_hours"]),
        (&json!(1), &json!(5))
    );
    assert_eq!(plan["build"], built(turn.root(), "demo").unwrap());
    turn.put("demo/index.html", "changed since it was made ready")?;
    assert_eq!(sites.finished(&turn.record), None);
    let (said, change) = sites.deliver(&turn.record, "Built.".into());
    let why = SAID.at("changed_since").words();
    assert_eq!((said, change), (format!("Built.\n\n{why}"), None));
    run(&mut sites, &mut turn, build).unwrap();
    assert!(sites.finished(&turn.record).is_some());
    Ok(())
}

#[test]
fn a_new_site_is_seen_by_everyone_only_where_the_words_and_the_call_say_so() -> Result<()> {
    for wanted in ["private", "public", "build"] {
        let mut turn = Turn::new(&[("demo/index.html", "Lights")])?;
        let words = format!("Make a site in demo and share it: {wanted}.");
        set(
            &mut turn,
            &[("words", &words), ("scope", "CHANGE"), ("site", wanted)],
        );
        let mut build = json!({"action": "publish", "folder": "/workspace/demo/index.html"});
        let mut sites = Sites::new(Vec::new(), String::new(), false);
        run(&mut sites, &mut turn, build.clone()).unwrap();
        let plan = sites.finished(&turn.record).unwrap_or_default();
        assert_eq!(
            (field(&plan, "visibility"), field(&plan, "title")),
            ("private", "demo")
        );
        // Others see this one.
        let mut there = Sites::new(vec![site("a", "demo", "demo")], String::new(), false);
        let built = run(&mut there, &mut turn, build.clone());
        match wanted {
            "private" => assert_eq!(built.err().as_deref(), Some(NOT_ASKED)),
            _ => assert!(built.is_ok()),
        }
        build["visibility"] = "public".into();
        let opened = run(&mut sites, &mut turn, build);
        if wanted == "public" {
            assert!(opened.is_ok());
            let plan = sites.finished(&turn.record).unwrap_or_default();
            assert_eq!(field(&plan, "visibility"), "public");
        } else {
            assert_eq!(opened.err().as_deref(), Some(NOT_ASKED), "{wanted}");
        }
    }
    Ok(())
}

#[test]
fn only_the_server_says_that_a_site_did_not_change() {
    let said = "Hosted it again.\n\nSite staging completed. Final verification is incomplete.\n\n\
                Sites made no change. Completion was not verified.";
    assert_eq!(without_ours(said), "Hosted it again.");
    for ours in [
        SAID.at("incomplete").words(),
        SAID.at("unchanged").words(),
        SAID.at("changed_since").words(),
    ] {
        assert_eq!(without_ours(&format!("Built.\n\n{ours}")), "Built.");
    }
    let plain = "Built.\n\nNo other site changed.\n";
    assert_eq!(without_ours(plain), plain);
}

#[test]
fn a_site_of_the_chat_that_went_offline_is_hosted_again_as_it_is() -> Result<()> {
    let hosts = |link: &str, rows: Vec<Value>| {
        let mut turn = Turn::new(&[("demo/index.html", "Lights")]).unwrap();
        turn.label = "CHANGE";
        let words = "make it public again please";
        let task = [("words", words), ("scope", "CHANGE"), ("site", "public")];
        set(&mut turn, &task);
        let mut sites = Sites::new(rows, link.into(), false);
        let build = json!({"action": "publish", "folder": "demo", "visibility": "public"});
        run(&mut sites, &mut turn, build).map(|_| sites.finished(&turn.record).unwrap_or_default())
    };
    let again = hosts("/s/gone/", vec![tides()]).unwrap();
    assert_eq!(
        (&again["visibility"], &again["path"], &again["id"]),
        (&json!("public"), &json!("demo"), &Value::Null)
    );
    // Without one, or while it is online, a folder that nobody named is not shown to everybody.
    for (link, rows) in [("", vec![tides()]), ("/s/bay/", vec![bay()])] {
        assert!(hosts(link, rows).is_err_and(|why| why.contains("output folder")));
    }
    Ok(())
}

#[test]
fn what_only_the_user_sees_needs_no_wish_of_theirs() -> Result<()> {
    let built = |rows: Vec<Value>, label: &'static str, task: &[(&str, &str)], more: Value| {
        let mut turn = Turn::new(&[("demo/index.html", "Lights")]).unwrap();
        turn.label = label;
        set(
            &mut turn,
            &[("words", "sure"), ("scope", label), ("site", "none")],
        );
        set(&mut turn, task);
        let mut sites = Sites::new(rows, String::new(), false);
        let mut given = json!({"action": "publish", "folder": "demo"});
        for (name, value) in args(more) {
            given[name] = value;
        }
        run(&mut sites, &mut turn, given).map(|_| sites.finished(&turn.record).unwrap_or_default())
    };
    let seen_by = |who: &str| {
        let mut row = site("a", "Garden", "demo");
        row["visibility"] = who.into();
        vec![row, tides()]
    };
    let none = || json!({});
    let other = [("words", "Look at Tide tables")];
    let limit = [("no_changes", "yes")];
    let private = [("words", "Fix it, keep it private"), ("site", "private")];
    for (label, task) in [
        ("READ", &[][..]),
        (UNFINISHED, &[]),
        ("READ", &other),
        ("READ", &limit),
        ("CHANGE", &private),
    ] {
        let new = built(Vec::new(), label, task, none()).unwrap();
        assert_eq!(new["visibility"], "private", "{label}");
        let updated = built(seen_by("private"), label, task, none()).unwrap();
        assert_eq!(
            (&updated["id"], &updated["visibility"]),
            (&site("a", "", "")["id"], &Value::Null)
        );
        assert_eq!(updated["path"], "demo");
        // What others see, or would, takes the user's words.
        assert!(built(seen_by("public"), label, task, none()).is_err());
        let opens = json!({"visibility": "public"});
        assert!(built(Vec::new(), label, task, opens.clone()).is_err());
        assert!(built(seen_by("private"), label, task, opens).is_err());
    }
    // A wish to share in words that ask for no change opens nothing.
    let shared = [("words", "Make it public"), ("site", "public")];
    let new = built(Vec::new(), "READ", &shared, none()).unwrap();
    assert_eq!(new["visibility"], "private");
    for action in ["stop", "resume", "rollback", "rename"] {
        let id = site("a", "", "")["id"].clone();
        let change = json!({"action": action, "site": id, "title": "New"});
        let plan = built(seen_by("private"), "READ", &[], change.clone()).unwrap();
        assert_eq!((&plan["action"], &plan["id"]), (&json!(action), &id));
        let refused = built(seen_by("public"), "READ", &[], change);
        assert_eq!(refused.unwrap_err(), NOT_ASKED, "{action}");
    }
    let id = site("a", "", "")["id"].clone();
    let opens = built(
        seen_by("private"),
        "READ",
        &[],
        json!({"action": "public", "site": id}),
    );
    assert_eq!(opens.unwrap_err(), NOT_ASKED);
    Ok(())
}

/// Only files of the workspace become a site, for everyone or for the user alone.
#[test]
fn no_site_is_made_of_what_lies_beside_the_workspace() -> Result<()> {
    let away = tempfile::tempdir()?;
    std::fs::write(away.path().join("index.html"), "away")?;
    let mut turn = Turn::new(&[("demo/index.html", "Lights"), ("page/other.txt", "")])?;
    std::os::unix::fs::symlink(away.path(), turn.root().join("link"))?;
    let file = away.path().join("index.html");
    std::os::unix::fs::symlink(file, turn.root().join("page/index.html"))?;
    let whole = away.path().to_string_lossy().into_owned();
    let up = format!(
        "../{}",
        away.path().file_name().unwrap_or_default().display()
    );
    for path in [
        "link",
        "page",
        &whole,
        &up,
        "demo/../../demo",
        "/etc",
        "/proc/self",
    ] {
        let mut sites = Sites::new(Vec::new(), String::new(), false);
        let build = json!({"action": "publish", "folder": path});
        assert!(run(&mut sites, &mut turn, build).is_err(), "{path}");
        assert_eq!(sites.finished(&turn.record), None, "{path}");
    }
    // A folder that turns into a link after it was made ready is not followed either.
    let mut sites = Sites::new(Vec::new(), String::new(), false);
    run(
        &mut sites,
        &mut turn,
        json!({"action": "publish", "folder": "demo"}),
    )
    .unwrap();
    std::fs::remove_dir_all(turn.root().join("demo"))?;
    std::os::unix::fs::symlink(away.path(), turn.root().join("demo"))?;
    assert_eq!(sites.finished(&turn.record), None);
    Ok(())
}

#[test]
fn a_site_that_is_yet_to_be_made_is_none_of_those_there_are() -> Result<()> {
    let words = "Make a site like Lantern bay and let anyone see it.";
    let asks = Asks::of(words).with("site_meant", "new");
    assert_eq!(refused(asks.stages("public", &bay())), WHICH);
    let mut turn = Turn::new(&[("ferries/index.html", "Ferries")])?;
    let task = [
        ("words", words),
        ("scope", "CHANGE"),
        ("site", "public"),
        ("site_meant", "new"),
    ];
    set(&mut turn, &task);
    let mut sites = Sites::new(vec![bay()], "/s/bay/".into(), false);
    let mut build = json!({"action": "publish", "folder": "ferries", "title": "Ferries"});
    build["visibility"] = "public".into();
    // Neither the words nor this request know that folder.
    assert!(run(&mut sites, &mut turn, build.clone()).is_err());
    turn.record.fetched("ferries/index.html", "saved");
    run(&mut sites, &mut turn, build).unwrap();
    let plan = sites.finished(&turn.record).unwrap_or_default();
    assert_eq!(
        (field(&plan, "path"), field(&plan, "visibility")),
        ("ferries", "public")
    );
    Ok(())
}

#[test]
fn what_others_see_changes_only_with_the_words_it_was_asked_for_with() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    let mut sites = Sites::new(vec![bay()], String::new(), false);
    let task = [
        ("words", "Make Lantern bay public."),
        ("scope", "CHANGE"),
        ("site", "public"),
    ];
    set(&mut turn, &task);
    let opens = json!({"action": "public", "site": bay()["id"]});
    run(&mut sites, &mut turn, opens).unwrap();
    let said = |sites: &Sites, turn: &Turn| sites.deliver(&turn.record, "Done.".into());
    let (reply, plan) = said(&sites, &turn);
    assert_eq!(
        (&*reply, plan.map(|plan| plan["action"].clone())),
        ("Done.", Some("public".into()))
    );
    // The user steered: what was staged goes.
    turn.record.words_added();
    set(
        &mut turn,
        &[
            ("site", "none"),
            ("words", "Keep it private, change the title text."),
        ],
    );
    assert_eq!(said(&sites, &turn).1, None);
    Ok(())
}

#[test]
fn what_only_the_user_sees_is_hosted_as_it_is_at_the_end() -> Result<()> {
    let mut turn = Turn::new(&[("demo/index.html", "Lights")])?;
    let mut sites = Sites::new(Vec::new(), String::new(), false);
    let build = json!({"action": "publish", "folder": "demo"});
    run(&mut sites, &mut turn, build).unwrap();
    turn.put("demo/index.html", "Brighter lights")?;
    turn.record.words_added();
    turn.record.fetched("demo/map.png", "refused");
    let (reply, plan) = sites.deliver(&turn.record, "Built.".into());
    assert_eq!(reply, "Built.");
    assert_eq!(
        plan.unwrap_or_default()["build"],
        built(turn.root(), "demo").unwrap()
    );
    std::fs::remove_file(turn.root().join("demo/index.html"))?;
    assert_eq!(sites.deliver(&turn.record, "Built.".into()).1, None);
    Ok(())
}

#[test]
fn the_question_which_site_never_hides_that_nothing_changed() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    let mut sites = Sites::new(vec![bay(), tides()], String::new(), false);
    set(
        &mut turn,
        &[
            ("words", "Make my site public."),
            ("scope", "CHANGE"),
            ("site", "public"),
        ],
    );
    assert!(
        run(
            &mut sites,
            &mut turn,
            json!({"action": "public", "site": bay()["id"]})
        )
        .is_err()
    );
    let said = |turn: &Turn, reply: &str| sites.deliver(&turn.record, reply.into()).0;
    let asks = "Which one?\n\n- Lantern bay\n- Tide tables";
    let unchanged = SAID.at("unchanged").words();
    for reply in [asks, "It is public now."] {
        assert_eq!(said(&turn, reply), format!("{unchanged}\n\n{reply}")); // whatever it claims
    }
    Ok(())
}
