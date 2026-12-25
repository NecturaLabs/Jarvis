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
            json!({"action": action, "id": row["id"], "title": "New"}),
        )?;
        sites
            .finished(&turn.record)
            .cloned()
            .ok_or_else(|| "it is not finished".into())
    }
}

fn run(sites: &mut Sites, turn: &mut Turn, given: Value) -> Result<Done, String> {
    let (mut ask, request) = (turn.scoped(), turn.request.clone());
    let done = sites.run(&mut turn.record, &args(given), &request, &mut ask);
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
fn sites_are_listed_shown_and_changed_by_their_id() -> Result<()> {
    let (mut turn, row) = (Turn::new(&[])?, bay());
    let mut sites = Sites::new(vec![row.clone()], String::new(), false);
    let list = run(&mut sites, &mut turn, json!({"action": "list"})).unwrap();
    assert_eq!(
        (list.text, &*list.origin),
        (json!([row]).to_string(), "file")
    );
    // An earlier reply may say otherwise.
    let lists = |rows: &[Value], turn: &mut Turn| {
        let mut sites = Sites::new(rows.to_vec(), String::new(), false);
        run(&mut sites, turn, json!({"action": "list"})).map(|done| done.text)
    };
    let none = SAID.at("none_hosted").words();
    assert_eq!(lists(&[], &mut turn).unwrap(), none);
    let mut expired = row.clone();
    expired["live"] = false.into();
    let told = lists(&[expired], &mut turn).unwrap();
    assert!(told.ends_with(SAID.at("only_live").words()), "{told}");
    let shown = run(
        &mut sites,
        &mut turn,
        json!({"action": "inspect", "id": row["id"]}),
    );
    assert_eq!(shown.map(|done| done.text), Ok(row.to_string()));
    let other = run(
        &mut sites,
        &mut turn,
        json!({"action": "inspect", "id": "b".repeat(32)}),
    );
    assert!(other.is_err_and(|why| why.contains("matching site")));
    // Without an ID it is a page that is not hosted yet.
    for action in ["public", "private", "rename"] {
        let given = json!({"action": action, "path": "artifacts/research/tides.html"});
        let why = run(&mut sites, &mut turn, given);
        assert!(
            why.is_err_and(|why| why.contains("action=build")),
            "{action}"
        );
    }
    let page = json!({"action": "build", "path": "artifacts/research/tides.html"});
    let why = run(&mut sites, &mut turn, page);
    assert!(why.is_err_and(|why| why.contains("copy the page there as index.html")));
    let words = "Rename Lantern bay to Spring.";
    set(
        &mut turn,
        &[("words", words), ("scope", "CHANGE"), ("site", "rename")],
    );
    let change = json!({"action": "rename", "id": row["id"]});
    let untitled = run(&mut sites, &mut turn, change.clone());
    assert!(untitled.is_err_and(|why| why.contains("title")));
    let mut titled = change;
    titled["title"] = "Spring".into();
    turn.request.foreign = true;
    let foreign = run(&mut sites, &mut turn, titled.clone());
    assert!(foreign.is_err_and(|why| why.contains("direct user")));
    turn.request.foreign = false;
    assert!(run(&mut sites, &mut turn, titled.clone()).is_ok());
    titled["revision"] = 1.into();
    assert_eq!(sites.finished(&turn.record), Some(&titled));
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
    for (label, action) in [
        ("READ", "stop"),
        ("PREFERENCE", "stop"),
        ("COMMAND", "build"),
    ] {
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
fn a_build_is_of_what_was_looked_at_and_of_the_sites_own_folder() -> Result<()> {
    let mut turn = Turn::new(&[("demo/index.html", "one")])?;
    let row = site("a", "Garden", "demo");
    let mut sites = Sites::new(vec![row.clone()], String::new(), false);
    turn.preview("demo", "a").unwrap();
    set(
        &mut turn,
        &[
            ("words", "Update Garden."),
            ("scope", "CHANGE"),
            ("site", "build"),
        ],
    );
    let build = json!({"action": "build", "id": row["id"], "ttl_hours": 5});
    let mut other = build.clone();
    other["path"] = "other".into();
    let elsewhere = run(&mut sites, &mut turn, other);
    assert!(elsewhere.is_err_and(|why| why.contains("own output")));
    run(&mut sites, &mut turn, build.clone()).unwrap();
    let plan = sites.finished(&turn.record).cloned().unwrap_or_default();
    assert_eq!(
        (&plan["revision"], &plan["ttl_hours"]),
        (&json!(1), &json!(5))
    );
    assert_eq!(plan["build"], turn.record.preview_content);
    turn.put("demo/index.html", "changed since it was looked at")?;
    assert_eq!(sites.finished(&turn.record), None);
    let again = run(&mut sites, &mut turn, build);
    assert!(again.is_err_and(|why| why.contains("Open the final build")));
    Ok(())
}

#[test]
fn a_new_site_is_seen_by_whom_the_words_say() -> Result<()> {
    for wanted in ["private", "public", "build"] {
        let mut turn = Turn::new(&[("demo/index.html", "Lights")])?;
        turn.preview("demo", "a").unwrap();
        let words = format!("Make a site in demo and share it: {wanted}.");
        set(
            &mut turn,
            &[("words", &words), ("scope", "CHANGE"), ("site", wanted)],
        );
        let build = json!({"action": "build", "path": "/workspace/demo/index.html"});
        let mut sites = Sites::new(Vec::new(), String::new(), false);
        run(&mut sites, &mut turn, build.clone()).unwrap();
        let plan = sites.finished(&turn.record).cloned().unwrap_or_default();
        let seen = if wanted == "public" {
            "public"
        } else {
            "private"
        };
        assert_eq!(
            (field(&plan, "visibility"), field(&plan, "title")),
            (seen, "demo")
        );
        let mut there = Sites::new(vec![site("a", "demo", "demo")], String::new(), false);
        let built = run(&mut there, &mut turn, build);
        match wanted {
            "private" => assert_eq!(built.err().as_deref(), Some(NOT_ASKED)),
            _ => assert!(built.is_ok()),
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
        UNVERIFIED,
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
        turn.preview("demo", "a").unwrap();
        turn.label = "CHANGE";
        let words = "make it public again please";
        let task = [("words", words), ("scope", "CHANGE"), ("site", "public")];
        set(&mut turn, &task);
        let mut sites = Sites::new(rows, link.into(), false);
        let build = json!({"action": "build", "path": "demo"});
        run(&mut sites, &mut turn, build)
            .map(|_| sites.finished(&turn.record).cloned().unwrap_or_default())
    };
    let again = hosts("/s/gone/", vec![tides()]).unwrap();
    assert_eq!(
        (&again["visibility"], &again["path"], &again["id"]),
        (&json!("public"), &json!("demo"), &Value::Null)
    );
    // Without one, or while it is online, a folder that nobody named is not shown to everybody.
    for (link, rows) in [("", vec![tides()]), ("/s/bay/", vec![bay()])] {
        assert!(hosts(link, rows).is_err_and(|why| why.contains("verified output")));
    }
    Ok(())
}

#[test]
fn a_build_that_only_the_user_sees_needs_no_wish_of_theirs() -> Result<()> {
    let built = |rows: Vec<Value>, label: &'static str, task: &[(&str, &str)]| {
        let mut turn = Turn::new(&[("demo/index.html", "Lights")]).unwrap();
        turn.preview("demo", "a").unwrap();
        turn.label = label;
        set(
            &mut turn,
            &[("words", "sure"), ("scope", label), ("site", "none")],
        );
        set(&mut turn, task);
        let mut sites = Sites::new(rows, String::new(), false);
        let build = json!({"action": "build", "path": "demo"});
        run(&mut sites, &mut turn, build)
            .map(|_| sites.finished(&turn.record).cloned().unwrap_or_default())
    };
    let seen_by = |who: &str| {
        let mut row = site("a", "Garden", "demo");
        row["visibility"] = who.into();
        vec![row, tides()]
    };
    let new = built(Vec::new(), "READ", &[]).unwrap();
    assert_eq!(new["visibility"], "private");
    let updated = built(seen_by("private"), "READ", &[]).unwrap();
    assert_eq!(
        (&updated["id"], &updated["visibility"]),
        (&site("a", "", "")["id"], &Value::Null)
    );
    // What others see, another site that the words name, a limit and a stop.
    assert_eq!(
        built(seen_by("public"), "READ", &[]).unwrap_err(),
        NOT_ASKED
    );
    let other = [("words", "Look at Tide tables")];
    assert_eq!(
        built(seen_by("private"), "READ", &other).unwrap_err(),
        WHICH
    );
    let limit = [("no_changes", "yes")];
    assert_eq!(built(Vec::new(), "READ", &limit).unwrap_err(), NOT_ASKED);
    assert!(built(Vec::new(), UNFINISHED, &limit).is_err());
    // Nobody could tell what the words ask for, or they only ask to keep it private.
    let private = [("words", "Fix it, keep it private"), ("site", "private")];
    for (label, task) in [(UNFINISHED, &[][..]), ("CHANGE", &private)] {
        let updated = built(seen_by("private"), label, task).unwrap();
        assert_eq!(updated["path"], "demo", "{label}");
    }
    assert!(built(seen_by("public"), UNFINISHED, &[]).is_err());
    // A wish to share in words that ask for no change opens nothing.
    let shared = [("words", "Make it public"), ("site", "public")];
    let new = built(Vec::new(), "READ", &shared).unwrap();
    assert_eq!(new["visibility"], "private");
    assert_eq!(built(Vec::new(), "STOPPED", &[]).unwrap_err(), NOT_ASKED);
    Ok(())
}

#[test]
fn a_site_that_is_yet_to_be_made_is_none_of_those_there_are() -> Result<()> {
    let words = "Make a site like Lantern bay and let anyone see it.";
    let asks = Asks::of(words).with("site_meant", "new");
    assert_eq!(refused(asks.stages("public", &bay())), WHICH);
    let mut turn = Turn::new(&[("ferries/index.html", "Ferries")])?;
    turn.preview("ferries", "a").unwrap();
    let task = [
        ("words", words),
        ("scope", "CHANGE"),
        ("site", "public"),
        ("site_meant", "new"),
    ];
    set(&mut turn, &task);
    let mut sites = Sites::new(vec![bay()], "/s/bay/".into(), false);
    let build = json!({"action": "build", "path": "ferries", "title": "Ferries"});
    // Neither the words nor this request know that folder.
    assert!(run(&mut sites, &mut turn, build.clone()).is_err());
    turn.record.fetched("ferries/index.html", "saved");
    turn.preview("ferries", "b").unwrap();
    run(&mut sites, &mut turn, build).unwrap();
    let plan = sites.finished(&turn.record).cloned().unwrap_or_default();
    assert_eq!(
        (field(&plan, "path"), field(&plan, "visibility")),
        ("ferries", "public")
    );
    Ok(())
}

#[test]
fn a_change_is_made_only_by_a_request_that_came_to_its_end() -> Result<()> {
    let mut turn = Turn::new(&[])?;
    let mut sites = Sites::new(vec![bay()], String::new(), false);
    let task = [
        ("words", "Make Lantern bay public."),
        ("scope", "CHANGE"),
        ("site", "public"),
    ];
    set(&mut turn, &task);
    run(
        &mut sites,
        &mut turn,
        json!({"action": "public", "id": bay()["id"]}),
    )
    .unwrap();
    let said = |sites: &Sites, turn: &Turn| {
        sites.deliver(&turn.record, "Done.".into(), &mut |_| {
            unreachable!("nothing was built")
        })
    };
    let incomplete = format!("Done.\n\n{}", SAID.at("incomplete").words());
    assert_eq!(said(&sites, &turn), (incomplete, None));
    turn.record.is_complete = true;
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
    turn.record.is_complete = true;
    assert_eq!(said(&sites, &turn).1, None);
    Ok(())
}

#[test]
fn a_build_is_hosted_only_for_a_reply_of_finished_work() -> Result<()> {
    let mut turn = Turn::new(&[("demo/index.html", "Lights")])?;
    turn.preview("demo", "a").unwrap();
    set(
        &mut turn,
        &[
            ("words", "Make demo a site."),
            ("scope", "CHANGE"),
            ("site", "build"),
        ],
    );
    let mut sites = Sites::new(Vec::new(), String::new(), false);
    run(
        &mut sites,
        &mut turn,
        json!({"action": "build", "path": "demo"}),
    )
    .unwrap();
    turn.record.is_complete = true;
    let mut asked = Vec::new();
    let mut verified = |is_verified: bool| {
        let mut verify = |reply: &str| {
            asked.push(reply.to_owned());
            is_verified
        };
        sites.deliver(&turn.record, "Built.".into(), &mut verify)
    };
    assert!(verified(true).1.is_some());
    let (reply, plan) = verified(false);
    assert_eq!(plan, None);
    assert!(reply.starts_with("Built.\n\nSites made no change."));
    assert_eq!(asked, ["Built.", "Built."]);
    Ok(())
}

#[test]
fn a_build_of_ones_own_is_hosted_also_when_the_check_says_nothing_of_sites() -> Result<()> {
    // As after a check that did not finish, or that went on with a request that is not there.
    for label in [UNFINISHED, "READ"] {
        let mut turn = Turn::new(&[("demo/index.html", "Lights")])?;
        turn.preview("demo", "a").unwrap();
        turn.label = label;
        set(&mut turn, &[("words", "sure"), ("scope", label)]);
        let mut sites = Sites::new(Vec::new(), String::new(), false);
        let build = json!({"action": "build", "path": "demo"});
        run(&mut sites, &mut turn, build).unwrap();
        turn.record.is_complete = true;
        let (reply, plan) = sites.deliver(&turn.record, "Built.".into(), &mut |_| true);
        assert_eq!(reply, "Built.");
        assert_eq!(plan.unwrap_or_default()["visibility"], "private");
    }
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
    turn.record.is_complete = true;
    assert!(
        run(
            &mut sites,
            &mut turn,
            json!({"action": "public", "id": bay()["id"]})
        )
        .is_err()
    );
    let said = |turn: &Turn, reply: &str| {
        let mut verify = |_: &str| unreachable!("nothing was built");
        sites.deliver(&turn.record, reply.into(), &mut verify).0
    };
    let asks = "Which one?\n\n- Lantern bay\n- Tide tables";
    let unchanged = SAID.at("unchanged").words();
    assert_eq!(said(&turn, asks), format!("{unchanged}\n\n{asks}")); // whatever it claims
    assert!(said(&turn, "It is public now.").ends_with(SAID.at("incomplete").words()));
    set(&mut turn, &[("site", "stop")]);
    assert!(said(&turn, "It is offline now.").starts_with(unchanged));
    Ok(())
}

#[test]
fn a_reply_that_asks_is_told_from_one_that_does_not() {
    for (reply, asks) in [
        ("Which one?", true),
        ("**Which one?**\n\n1. A\n2) B\n• C\n", true),
        ("Which one? The bay.", false),
        ("Which one?\n\nThe bay\n- A", false),
        ("Which one?\n\n123. A", false),
        ("- A", false),
        ("", false),
    ] {
        assert_eq!(asks_back(reply), asks, "{reply}");
    }
}
