//! Does calls of tools as a request of the PC does them, to compare them with Python's.
//!
//! `group <tools of: ask|chat> <mode: normal|coding> [<port>]` reads a line of JSON for each call:
//! `{"tool", "args", "request": {…}, "message", "beside", "has_acted", "heard", "is_contained", "gave"}`,
//! all but the first two left out where they are the usual ones. `request` is that of
//! `contracts/cases/gate.json`, and `gave` what a file showed before. With a port the network is a test's.
//! With `goes_on` it is a call of the same request as the one before. The model reads all of a result, or
//! what `reads` says: so many characters of its text. `given` has the texts whose numbers somebody gave:
//! `{"words", "remembered", "results"}`. The conversation is the one in `JARVIS_SESSION`.
//! The answer is a line, too: what the gate must know, the bound arguments, the summary, and the result
//! or why there is none. Settings and files are those of the environment (`HOME`, `XDG_…`), so give it a home of its own.

use std::{
    io::{self, BufRead as _},
    path::Path,
    process::ExitCode,
    sync::Arc,
    time::{Duration, Instant},
};

use jarvis_agent::{
    groups,
    setup::Setup,
    tool::{Asked, Desk, Done, Failed, Given, Group, Moment, Once},
};
use jarvis_engine::inert;
use jarvis_gate::Request;
use jarvis_operations::{Ask, Channel, Front, There, Voice, offered, pc};
use jarvis_services::{Mode, Place};
use jarvis_settings::folders::Folders;
use jarvis_system::scope::Stop;
use jarvis_toolbox::Toolbox;
use jarvis_tools_web::wire::{System, Wire, authorities};
use relay::Relay;
use serde_json::{Value, json};

#[path = "../../tools/examples/relay/mod.rs"]
mod relay;

fn told(done: Result<Done, Failed>) -> Value {
    match done {
        Err(failed) => json!({
            "how": format!("{:?}", failed.how),
            "why": failed.why,
            "origin": failed.origin,
            "note": failed.note,
        }),
        Ok(done) => json!({
            "text": done.text,
            "origin": done.origin,
            "ok": done.is_ok,
            "spoken": done.spoken,
            "written": done.written,
            "note": done.note,
            "picture": done.picture,
            "looks": done.looks,
            "acted": done.has_acted,
            "uncertain": done.is_uncertain,
            "quiet": done.is_quiet,
            "truncated": done.is_truncated,
            "effort": done.effort,
            "mode": done.mode,
            "forgets": done.forgets,
            "prose": done.prose,
            "entries": done.entries.iter().map(|entry| {
                [&entry.path, &entry.source, &entry.namespace, &entry.spelling]
            }).collect::<Vec<_>>(),
        }),
    }
}

fn texts(given: &Value) -> Vec<Arc<str>> {
    let given = given.as_array().into_iter().flatten();
    given.filter_map(Value::as_str).map(Arc::from).collect()
}

/// One call from its line.
fn call(
    asked: &Value,
    setup: &Setup,
    groups: &[Box<dyn Group>],
    desk: &Desk,
    once: &mut Arc<Once>,
) -> Value {
    let name = asked["tool"].as_str().unwrap_or_default();
    let tool = setup.tools.iter().find(|tool| tool.name == name);
    let group = groups.iter().find(|group| group.has(name));
    let (Some(tool), Some(group)) = (tool, group) else {
        return json!({"unknown": name});
    };
    let args = match tool.check(&asked["args"]) {
        Ok(args) => args,
        Err(why) => return json!({"wrong": why}),
    };
    let mut request = json!({
        "foreign": false, "delegated": false, "scheduled": false, "overlap": false, "noted": "",
        "private": false, "words": [], "outside": [], "first_outside": null, "heard": [], "lost": [],
        "keeps": 1_000_000, "printed": [], "before": {}, "inspected": [],
    });
    for (name, value) in asked["request"].as_object().into_iter().flatten() {
        request[name] = value.clone();
    }
    let request: Request = match serde_json::from_value(request) {
        Ok(request) => request,
        Err(error) => return json!({"wrong": error.to_string()}),
    };
    if asked["goes_on"] != true {
        *once = Arc::default();
    }
    let reads = asked["reads"].as_u64().map(usize::try_from);
    let reads = reads.and_then(Result::ok).unwrap_or(usize::MAX);
    let moment = Moment {
        request: Arc::new(request),
        is_contained: asked["is_contained"] == true,
        heard: asked["heard"].as_str().unwrap_or_default().into(),
        message: asked["message"].as_u64().unwrap_or(1),
        beside: 1,
        has_acted: asked["has_acted"] == true,
        until: Instant::now() + Duration::from_secs(90),
        given: Arc::new(Given {
            words: texts(&asked["given"]["words"]),
            remembered: texts(&asked["given"]["remembered"]),
            results: texts(&asked["given"]["results"]),
        }),
        once: once.clone(),
    };
    for group in groups {
        if !moment.request.scheduled {
            group.heard(&moment.request.owner());
        }
        group.gave(asked["gave"].as_str().unwrap_or_default());
    }
    let asked = |args| Asked {
        tool,
        args,
        moment: &moment,
        desk,
    };
    let facts = group.facts(&asked(&args));
    let bound = group.prepare(&asked(&args));
    let logged = bound.as_ref().map(|bound| group.withheld(name, bound));
    let facts = facts.map(|facts| json!([facts.serious, facts.is_unsteered, facts.withheld]));
    let done = match &bound {
        Ok(bound) => group.run(&asked(bound)),
        Err(failed) => Err(failed.clone()),
    };
    if let (Ok(bound), Ok(done)) = (&bound, &done) {
        let text: String = inert(&done.text).chars().take(reads).collect();
        let origin = &done.origin;
        let read = format!("<data origin=\"{origin}\">{text}</data>\n{}", done.note);
        group.delivered(&asked(bound), &read);
    }
    json!({
        "facts": facts.unwrap_or_else(|failed| failed.why.into()),
        "summary": group.summary(&asked(bound.as_ref().unwrap_or(&args))),
        "withheld": logged.ok(),
        "kept": done.as_ref().ok().map(|done| group.kept(&done.text)),
        "bound": bound.ok(),
        "done": told(done),
    })
}

fn main() -> Result<ExitCode, Box<dyn std::error::Error>> {
    // The toolbox starts this program for the sandbox of a download and for searches.
    if let Some(code) = jarvis_toolbox::helped() {
        return Ok(code);
    }
    let args: Vec<String> = std::env::args().skip(1).collect();
    let is = |at: usize, word: &str| args.get(at).is_some_and(|arg| arg == word);
    let mode = if is(1, "coding") {
        Mode::Coding
    } else {
        Mode::Normal
    };
    let folders = Folders::of_user().ok_or("no home")?;
    let python = std::env::var_os("VIRTUAL_ENV").unwrap_or_else(|| "/usr".into());
    let python = Path::new(&python).join("bin/python3");
    let place = Place::new(&folders, false, &python).ok_or("no place")?;
    let settings = place.settings()?.values;
    let mut setup = Setup::of(
        Front::Ask,
        mode,
        false,
        &settings,
        &place,
        "1",
        &Voice::default(),
    )?;
    let mut channel = Front::Ask.channel();
    if is(0, "chat") {
        channel = Channel::Chat;
        let boundary = pc::boundary(&setup.values, &place, true).ok_or("no boundary")?;
        let there = There::of_pc(&setup.values, &place, &boundary).ok_or("no tools")?;
        let ask = Ask::of_channel(channel, mode == Mode::Coding, &setup.values, &there);
        setup.tools = offered(&ask)?;
    }
    let here = jarvis_toolbox::Place::here("/proc/self/exe", None);
    let wire: Arc<dyn Wire> = match args.get(2) {
        Some(port) => Arc::new(Relay(port.parse()?)),
        None => {
            let roots = Path::new("/etc/ssl/certs/ca-certificates.crt");
            Arc::new(System::new(authorities(roots)?)?)
        }
    };
    let session = std::env::var("JARVIS_SESSION").unwrap_or_else(|_| "a".into());
    let desk = Desk {
        toolbox: Arc::new(Toolbox::new(here, wire)?),
        place,
        values: setup.values.clone(),
        limits: setup.limits.clone(),
        channel,
        is_service: false,
        offered: setup.tools.iter().map(|tool| tool.name.clone()).collect(),
        version: "1.2.3".into(),
        session: session.clone(),
        request: "a".into(),
        stop: Stop::default(),
    };
    let groups = groups::all(&desk.values, &desk.place, &session);
    let mut once = Arc::default();
    for line in io::stdin().lock().lines() {
        let asked = serde_json::from_str(&line?)?;
        println!("{}", call(&asked, &setup, &groups, &desk, &mut once));
    }
    Ok(ExitCode::SUCCESS)
}
