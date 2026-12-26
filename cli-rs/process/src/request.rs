//! One request, from its `start` to what goes into `finish`.
use crate::{
    Place,
    host::{Page, Program, received},
    link::{Link, shown},
    messages::{Offer, Part, Resume, Side, Start},
};
use anyhow::{Context, Result, bail, ensure};
use jarvis_engine::{
    Abilities, Conversation, Submission,
    agent::{Asked, Ran, Runtime, Since, Unreadable, heard_at, overheard, shorten, woken},
    conversation::{Forgotten, chat_field},
    given::{Given, KEPT, OWN},
};
use serde_json::{Map, Value, json};
use std::{
    collections::BTreeSet,
    ops::Range,
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};

/// Boundaries of this process never fall away, so the mode that lifts them does not exist here.
const MODES: [&str; 5] = ["ask", "auto_edit", "plan", "read_only", "yolo"];

pub fn run(start: Start, place: Option<&Place>, link: &Arc<Link>) -> Value {
    match prepare(start, place, link) {
        Ok((mut rt, ask, forgotten)) => {
            let turns = rt.host.conv.turns().len();
            let private = ask.private;
            let mut did = Map::new();
            if let Some(gone) = forgotten {
                did.insert("forgotten".into(), json!(gone));
            }
            let result = if let Some(focus) = &ask.compact {
                summarize(&mut rt, focus, link).map(|done| {
                    did.insert("compacted".into(), json!(done));
                    String::new()
                })
            } else if ask.prime {
                read_ahead(&mut rt, link).map(|done| {
                    did.insert("primed".into(), json!(done));
                    String::new()
                })
            } else {
                carry_out(&mut rt, ask, link)
            };
            ended(&rt, result, turns, private, did, link)
        }
        Err(error) => {
            let why: String = format!("{error:#}").chars().take(1000).collect();
            json!({"outcome":"failed","code":"invalid_start","error":why})
        }
    }
}

/// The request itself, once everything around it is set up.
struct Ask {
    compact: Option<String>,
    /// Only the model reads ahead.
    prime: bool,
    words: Words,
    /// Only words heard in the computer's own sound ask for it.
    overheard: bool,
    pictures: Vec<String>,
    /// Some of it is from the user's own files, commands or conversations.
    private: bool,
    resume: Option<(Value, Since)>,
    ran: Option<Ran>,
}

fn name(text: &str, most: usize) -> bool {
    (1..=most).contains(&text.len())
        && text
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
}

fn prepare(
    mut start: Start,
    place: Option<&Place>,
    link: &Arc<Link>,
) -> Result<(Runtime<Program>, Ask, Option<Forgotten>)> {
    ensure!(name(&start.request, 64), "Invalid request name");
    ensure!(name(&start.session, 128), "Invalid session name");
    ensure!(MODES.contains(&start.mode.as_str()), "Unknown mode");
    ensure!(jarvis_contracts::is_effort(&start.effort), "Unknown effort");
    ensure!(
        (4096..=4_000_000).contains(&start.window),
        "Invalid context window"
    );
    ensure!(
        !start.abilities.outside.is_empty()
            && start
                .abilities
                .outside
                .bytes()
                .all(|b| b.is_ascii_lowercase()),
        "Name what text from outside is called"
    );
    ensure!(
        start.abilities.person.len() <= 40
            && start
                .abilities
                .person
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b == b' '),
        "Name the person in a few plain words"
    );
    let given = defined(&mut start.tools, &start.abilities)?;
    let here = offered(&start.tools, &given, place)?;
    let mut conv = conversation(&mut start)?;
    let forgotten = conv.forget(
        Duration::from_millis(start.chat.idle_ms),
        Duration::from_secs(start.limits.forget_after),
        Duration::from_secs(start.limits.forget_outside_after),
    );
    let compact = start.compact.take();
    let alone = compact.is_some() || start.prime;
    let asks_nothing = start.pictures.is_empty() && start.ran.is_none();
    let nothing = asks_nothing && start.parts.is_empty() && start.resume.is_none();
    ensure!(
        !alone || nothing && !(compact.is_some() && start.prime),
        "A summary or reading ahead comes with no request"
    );
    let only_heard = start.overheard();
    let news = std::mem::take(&mut start.news);
    // What the other side adds in its own words asks for nothing, and a restart may have cut such a turn, too.
    let is_own = start.parts.iter().all(|part| part.origin == "own");
    let is_woken = !alone && asks_nothing && is_own && !news.is_empty();
    let mut words = if alone {
        Default::default()
    } else if is_woken {
        Words {
            input: woken(&news.join("\n\n")),
            outside: news.clone(),
            beside: beside(&start.parts),
            ..Words::default()
        }
    } else {
        words(&start.parts)?
    };
    if !only_heard {
        // In a request of the user's, only their words name what it acts on.
        words.outside.append(&mut words.granted);
    }
    let heard_parts = std::mem::take(&mut words.heard);
    let private = |part: &Part| {
        matches!(
            part.origin.as_str(),
            "file" | "shell" | "pc_audio" | "transcript"
        )
    };
    let ask = Ask {
        compact,
        prime: start.prime,
        words,
        overheard: only_heard,
        pictures: std::mem::take(&mut start.pictures),
        private: is_woken || start.parts.iter().any(private),
        resume: start.resume.take().map(taken_up),
        ran: start.ran.take().map(|ran| Ran {
            name: ran.name,
            args: ran.args.into(),
            result: received(ran.result),
        }),
    };
    ensure!(
        ask.ran.as_ref().is_none_or(|ran| ask.resume.is_none()
            && start.tools.iter().any(|tool| tool.name == ran.name)
            && given.defined(&ran.name).is_some()),
        "A call that ran before a new request is one of the defined tools it offers"
    );
    if !is_woken {
        link.tasks.untold(news); // the first step takes them in
    }
    let abilities = std::mem::take(&mut start.abilities);
    let (mode, effort) = (start.mode.clone(), start.effort.clone());
    let (window, vision, model) = (start.window, start.vision, start.model.clone());
    let acts_here = here.iter().find(|name| given.acts(name)).cloned();
    let host = Program::new(start, here, conv, place, &abilities, link.clone())?;
    let mut rt = Runtime::new(host, abilities, &mode, &effort);
    rt.given = given;
    if rt.abilities.speaks
        && let Some(name) = acts_here
    {
        // Nothing here would wait for words that are said while it is approved or checked.
        bail!(
            "Tool {name:?} changes something, so it runs on the other side of a request that speaks"
        );
    }
    if let Some((name, needs)) = rt.unusable() {
        bail!("Tool {name:?} is offered but needs {needs}");
    }
    rt.heard_parts = heard_parts;
    rt.context = window;
    rt.vision = vision;
    rt.selected = model;
    Ok((rt, ask, forgotten))
}

fn taken_up(resume: Resume) -> (Value, Since) {
    let finished = resume.finished.into_iter();
    let since = Since {
        finished: finished
            .map(|(id, result)| (id, received(result)))
            .collect(),
        waiting: resume.waiting,
        steers: resume.steers,
        said: resume.said,
    };
    (resume.checkpoint, since)
}

/// The tools that the other side defines. They run nowhere else.
fn defined(offers: &mut [Offer], abilities: &Abilities) -> Result<Given> {
    let (mut all, mut words) = (vec![], vec![]);
    for offer in offers {
        if let Some(text) = offer.description.take() {
            ensure!(
                offer.runs == Side::Here,
                "Tool {:?} runs on the other side, where a definition describes it",
                offer.name
            );
            words.push((offer.name.clone(), text));
        }
        if let Some(definition) = offer.definition.take() {
            ensure!(
                offer.runs == Side::There,
                "Tool {:?} is defined by the side that does not run it",
                offer.name
            );
            ensure!(
                offer.name != KEPT || !abilities.saves_notes,
                "The engine checks the notes itself, so nobody else can define {KEPT:?}"
            );
            all.push((offer.name.clone(), definition));
        }
    }
    Given::new(all)
        .and_then(|given| given.reword(words))
        .map_err(anyhow::Error::msg)
}

/// The tools that run in this process. Everything not offered stays off.
fn offered(offers: &[Offer], given: &Given, place: Option<&Place>) -> Result<BTreeSet<String>> {
    let mut here = BTreeSet::new();
    let mut seen = BTreeSet::new();
    for offer in offers {
        let name = offer.name.as_str();
        ensure!(given.lookup(name).is_some(), "Unknown tool {name:?}");
        ensure!(seen.insert(name), "Tool {name:?} is offered twice");
        if offer.runs == Side::There || OWN.contains(&name) {
            continue;
        }
        ensure!(
            jarvis_local::TOOLS.contains(&name),
            "Tool {name:?} cannot run in this process"
        );
        ensure!(
            place.is_some() || name == "calculate",
            "Tool {name:?} needs the folder this process was not started with"
        );
        here.insert(name.to_owned());
    }
    Ok(here)
}

/// The parts of a request, by whose words they are.
#[derive(Default)]
struct Words {
    /// What the model reads.
    input: String,
    /// What the user wrote of it.
    typed: String,
    /// What came from elsewhere.
    outside: Vec<String>,
    /// What was heard in the computer's own sound and may name what the request acts on.
    granted: Vec<String>,
    /// Where the input holds what was heard in that sound.
    heard: Vec<Range<usize>>,
    /// What the other side adds in its own words.
    beside: String,
}
fn words(parts: &[Part]) -> Result<Words> {
    let mut typed = vec![];
    let mut words = Words::default();
    let mut any = false;
    let mut join = |input: &mut String, text: &str| {
        if std::mem::replace(&mut any, true) {
            input.push_str("\n\n");
        }
        input.push_str(text);
    };
    for part in parts {
        let heard = part.origin == "pc_audio";
        ensure!(
            heard || !part.granted && part.note.is_empty(),
            "Only words heard in the computer's own sound have a note or a grant"
        );
        if part.origin == "user" {
            join(&mut words.input, &part.text);
            typed.push(part.text.as_str());
            continue;
        }
        if part.origin == "own" {
            continue;
        }
        ensure!(
            !part.origin.is_empty()
                && part
                    .origin
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b == b'_'),
            "Invalid origin"
        );
        let text = if heard && !part.note.is_empty() {
            overheard(&part.note, &part.text)
        } else {
            let text = part.text.replace('<', "&lt;").replace('>', "&gt;");
            format!("<data origin=\"{}\">{text}</data>", part.origin)
        };
        join(&mut words.input, &text);
        if heard {
            let from = words.input.len() - text.len();
            let at = heard_at(&text);
            words.heard.push(from + at.start..from + at.end);
        }
        if part.granted {
            words.granted.push(part.text.clone());
        } else {
            words.outside.push(part.text.clone());
        }
    }
    ensure!(any, "The request has no words");
    words.typed = typed.join("\n");
    words.beside = beside(parts);
    Ok(words)
}

/// What the other side adds in its own words.
fn beside(parts: &[Part]) -> String {
    let own = parts.iter().filter(|part| part.origin == "own");
    let own: Vec<_> = own.map(|part| part.text.as_str()).collect();
    own.join("\n\n")
}

/// Take the chat only as far as every field has the type the engine expects.
fn conversation(start: &mut Start) -> Result<Conversation> {
    let mut conv = Conversation::new(Path::new("."), &start.effort, jarvis_engine::now());
    conv.sid = start.session.clone();
    conv.meta["session_id"] = json!(start.session);
    for (key, value) in std::mem::take(&mut start.chat.meta) {
        ensure!(
            matches!(key.as_str(), "title" | "auto_title" | "token_ratio"),
            "Unknown chat field {key:?}"
        );
        ensure!(chat_field(&key, &value), "Invalid chat field {key:?}");
        conv.meta[&key] = value;
    }
    for (key, value) in std::mem::take(&mut start.chat.data) {
        let valid = match key.as_str() {
            "summary" | "summary_outside" | "summary_private" | "summary_upto" | "compact_meta" => {
                chat_field(&key, &value)
            }
            "plan" => value
                .as_array()
                .is_some_and(|rows| rows.iter().all(Value::is_object)),
            "touched" | "groups" => value
                .as_array()
                .is_some_and(|rows| rows.iter().all(Value::is_string)),
            "turns" => value.as_array().is_some_and(|rows| rows.iter().all(turn)),
            _ => bail!("Unknown chat field {key:?}"),
        };
        ensure!(valid, "Invalid chat field {key:?}");
        conv.data[&key] = value;
    }
    Ok(conv)
}
fn turn(value: &Value) -> bool {
    value["request"].is_string()
        && value["reply"].is_string()
        && (value["work"].is_null()
            || value["work"]
                .as_array()
                .is_some_and(|rows| rows.iter().all(|row| row["role"].is_string())))
}

/// Summarize the older turns because the user asked. False when there is nothing to summarize.
fn summarize(rt: &mut Runtime<Program>, focus: &str, link: &Arc<Link>) -> Result<bool> {
    let before = rt.context_estimate().used;
    let done = rt.compact_on_request(focus, &link.cancel)?;
    if done && rt.abilities.steps {
        let after = rt.context_estimate().used;
        let event =
            json!({"type":"compacted","of":"chat","before":before,"after":after,"failed":false});
        link.tell("event", json!({"event":event}));
    }
    Ok(done)
}

/// Have the model read what the next request begins with. False when that will change first.
fn read_ahead(rt: &mut Runtime<Program>, link: &Arc<Link>) -> Result<bool> {
    let mut page = Page {
        link: link.clone(),
        checkpoints: false,
    };
    rt.prime(&link.cancel, &mut page)
}

fn carry_out(rt: &mut Runtime<Program>, ask: Ask, link: &Arc<Link>) -> Result<String> {
    let mut page = Page {
        link: link.clone(),
        checkpoints: rt.abilities.checkpoints,
    };
    let asked = Asked {
        input: &ask.words.input,
        typed: &ask.words.typed,
        references: &ask.words.outside,
        overheard: ask.overheard.then_some(&*ask.words.granted),
        beside: &ask.words.beside,
        submission: Submission {
            pictures: ask.pictures,
            originals: vec![],
        },
        ran: ask.ran,
    };
    match ask.resume {
        Some((state, since)) => rt.resume(state, since, asked, &link.cancel, &mut page),
        None => rt.turn_with(asked, &link.cancel, &mut page),
    }
}

/// What goes into `finish`.
fn ended(
    rt: &Runtime<Program>,
    result: Result<String>,
    turns: usize,
    private: bool,
    did: Map<String, Value>,
    link: &Arc<Link>,
) -> Value {
    let is = |flag: &AtomicBool| flag.load(Ordering::Acquire);
    let (revoked, stopped, too_long) = (is(&link.revoked), is(&link.stopped), is(&link.too_long));
    if result.is_err() && link.over() && !(revoked || stopped || too_long) {
        // Whoever takes the request up has everything that counts.
        return json!({"outcome":"failed","code":"ended","error":"The process was told to end."});
    }
    let mut out = match &result {
        Err(_) if revoked => {
            json!({"outcome":"failed","code":"revoked","error":"The access to this request ended."})
        }
        Ok(reply) => json!({"outcome":"completed","reply":reply}),
        Err(_) if stopped => json!({"outcome":"stopped"}),
        Err(_) if too_long => {
            json!({"outcome":"failed","code":"too_large","error":"The request became too long to go on."})
        }
        // The other side stopped the answer while it was heard.
        Err(error) if error.is::<jarvis_engine::agent::Cancelled>() => json!({"outcome":"stopped"}),
        Err(error) => {
            let code = match error.downcast_ref::<crate::host::Refused>() {
                Some(refused) => refused.code.as_str(),
                None if error.is::<Unreadable>() => "invalid_checkpoint",
                None => error
                    .downcast_ref::<jarvis_engine::agent::Ended>()
                    .map_or("", |limit| limit.code),
            };
            json!({"outcome":"failed","code":code,"error":error.to_string()})
        }
    };
    for (key, what) in did {
        out[key] = what;
    }
    out["turn"] = json!(rt.host.conv.turns().get(turns));
    if private && out["turn"].is_object() {
        out["turn"]["private"] = json!(true);
    }
    out["receipts"] = json!(rt.receipts);
    out["checks"] = json!(rt.checks);
    if rt.proof.is_object() {
        out["proof"] = rt.proof.clone();
    }
    let data = &rt.host.conv.data;
    let keys = [
        "summary",
        "summary_outside",
        "summary_private",
        "summary_upto",
        "compact_meta",
        "plan",
        "touched",
        "groups",
    ];
    let chat: Map<String, Value> = keys
        .into_iter()
        .filter(|key| !data[key].is_null())
        .map(|key| (key.to_owned(), data[key].clone()))
        .collect();
    out["chat"] = json!({"data":chat,"meta":{}});
    let running = link.tasks.shown();
    if !running.is_empty() {
        out["tasks"] = shown(&running);
    }
    let news = link.tasks.notices();
    if !news.is_empty() {
        out["news"] = json!(news); // They came after its last step.
    }
    let tried = rt.host.tried();
    if !tried.is_empty() {
        out["chat"]["tried"] = json!(tried);
    }
    for key in ["title", "auto_title", "token_ratio"] {
        if !rt.host.conv.meta[key].is_null() {
            out["chat"]["meta"][key] = rt.host.conv.meta[key].clone();
        }
    }
    fitting(out, |out| !Link::fits("finish", out))
}

/// Leave out of `finish` what makes it too long to send, the least needed first.
fn fitting(mut out: Value, long: impl Fn(&Value) -> bool) -> Value {
    if long(&out)
        && let Some(work) = out["turn"]["work"].as_array_mut()
    {
        shorten(work);
    }
    for (key, less) in [
        ("receipts", json!([])),
        ("checks", json!([])),
        ("proof", json!({})),
        ("turn", Value::Null),
    ] {
        if long(&out) {
            out[key] = less;
        }
    }
    if long(&out) {
        // Its reply or the chat itself.
        return json!({"outcome":"failed","code":"too_large","error":"The answer is too long to send."});
    }
    out
}

/// The session's name decides where the local tools keep their private files.
pub fn local(
    start: &Start,
    place: &Place,
    abilities: &Abilities,
    tasks: &jarvis_local::Tasks,
) -> Result<jarvis_local::Local> {
    let mut local = jarvis_local::Local::new(
        place.folder.clone(),
        place.state.clone(),
        &start.session,
        &start.mode,
        false,
    )
    .map_err(anyhow::Error::msg)
    .context("The folder cannot be used")?;
    #[cfg(target_os = "linux")]
    {
        local.confinement.clone_from(&place.confinement);
    }
    local.set_one_shot(abilities.unattended);
    // Where the other side checks, it also says whether they may outlive the request.
    local.keeps = !start.checks || start.background_s.is_some();
    local.wakes = abilities.wakes;
    if let Some(seconds) = start.background_s {
        local.share(tasks.clone());
        tasks.limit(Duration::from_secs(seconds));
    }
    local.actions_checked = start.checks;
    local.hosted = start.checks;
    local.shut = jarvis_local::Shut::new(&start.shut.names, &start.shut.paths)
        .map_err(anyhow::Error::msg)?;
    let _ = local.bind_scratch(&std::env::temp_dir(), &start.session);
    Ok(local)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_finish_is_never_too_long_to_send() {
        let long = "tide".repeat(100);
        let limit = |out: &Value| out.to_string().len() > 300;
        let whole = |key: &str| {
            let mut out = json!({"outcome":"completed","reply":"Done.","turn":{"request":"Go"},
                "receipts":[{}],"checks":[{}],"proof":{"tested":true},"chat":{"data":{"summary":"Before"},"meta":{}}});
            match key {
                "reply" => out[key] = json!(long),
                "turn" => out[key]["request"] = json!(long),
                "chat" => out[key]["data"]["summary"] = json!(long),
                _ => out[key] = json!([long]),
            }
            fitting(out, limit)
        };
        for (key, left) in [
            ("turn", Value::Null),
            ("receipts", json!([])),
            ("checks", json!([])),
            ("proof", json!({})),
        ] {
            let out = whole(key);
            assert_eq!(out[key], left);
            // The chat keeps the exchange unless that itself is too long.
            assert_eq!(out["turn"].is_null(), key == "turn", "{key}");
            assert_eq!(out["reply"], "Done.", "{key}");
            assert_eq!(out["chat"]["data"]["summary"], "Before", "{key}");
        }
        for key in ["reply", "chat"] {
            let out = whole(key);
            assert_eq!(out["code"], "too_large", "{key}");
            assert!(!limit(&out));
        }
    }
}
