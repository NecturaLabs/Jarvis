//! One request, from its `start` to what goes into `finish`.
use crate::{
    Place,
    host::{Page, Program, received},
    link::Link,
    messages::{Offer, Part, Resume, Side, Start},
};
use anyhow::{Context, Result, bail, ensure};
use jarvis_engine::{
    Conversation, Submission,
    agent::{Asked, Runtime, Since, Unreadable, shorten},
    tools,
};
use serde_json::{Map, Value, json};
use std::{
    collections::BTreeSet,
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
};

/// The engine answers these itself.
const OWN: [&str; 3] = ["no_action", "todo_write", "use_tools"];
/// Boundaries of this process never fall away, so the mode that lifts them does not exist here.
const MODES: [&str; 5] = ["ask", "auto_edit", "plan", "read_only", "yolo"];

pub fn run(start: Start, place: Option<&Place>, link: &Arc<Link>) -> Value {
    match prepare(start, place, link) {
        Ok((rt, ask)) => carry_out(rt, ask, link),
        Err(error) => {
            json!({"outcome":"failed","code":"invalid_start","error":format!("{error:#}")})
        }
    }
}

/// The request itself, once everything around it is set up.
struct Ask {
    input: String,
    typed: String,
    outside: Vec<String>,
    pictures: Vec<String>,
    resume: Option<(Value, Since)>,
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
) -> Result<(Runtime<Program>, Ask)> {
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
    let here = offered(&start.tools, place)?;
    let conv = conversation(&mut start)?;
    let (input, typed, outside) = words(&start.parts)?;
    let ask = Ask {
        input,
        typed,
        outside,
        pictures: std::mem::take(&mut start.pictures),
        resume: start.resume.take().map(taken_up),
    };
    let abilities = std::mem::take(&mut start.abilities);
    let (mode, effort) = (start.mode.clone(), start.effort.clone());
    let (window, vision, model) = (start.window, start.vision, start.model.clone());
    let host = Program::new(start, here, conv, place, &abilities, link.clone())?;
    let mut rt = Runtime::new(host, abilities, &mode, &effort);
    if let Some((name, needs)) = rt.unusable() {
        bail!("Tool {name:?} is offered but needs {needs}");
    }
    rt.context = window;
    rt.vision = vision;
    rt.selected = model;
    Ok((rt, ask))
}

fn taken_up(resume: Resume) -> (Value, Since) {
    let finished = resume.finished.into_iter();
    let since = Since {
        finished: finished
            .map(|(id, result)| (id, received(result)))
            .collect(),
        waiting: resume.waiting,
        steers: resume.steers,
    };
    (resume.checkpoint, since)
}

/// The tools that run in this process. Everything not offered stays off.
fn offered(offers: &[Offer], place: Option<&Place>) -> Result<BTreeSet<String>> {
    let mut here = BTreeSet::new();
    let mut seen = BTreeSet::new();
    for offer in offers {
        let name = offer.name.as_str();
        ensure!(tools::lookup(name).is_some(), "Unknown tool {name:?}");
        ensure!(seen.insert(name), "Tool {name:?} is offered twice");
        if offer.runs == Side::There || OWN.contains(&name) {
            continue;
        }
        ensure!(
            jarvis_local::TOOLS.contains(&name),
            "Tool {name:?} cannot run in this process"
        );
        ensure!(
            place.is_some(),
            "Tool {name:?} needs the folder this process was not started with"
        );
        here.insert(name.to_owned());
    }
    Ok(here)
}

/// What the model reads, what the user wrote of it, and what came from elsewhere.
fn words(parts: &[Part]) -> Result<(String, String, Vec<String>)> {
    let (mut input, mut typed, mut outside) = (vec![], vec![], vec![]);
    for part in parts {
        if part.origin == "user" {
            input.push(part.text.clone());
            typed.push(part.text.as_str());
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
        let text = part.text.replace('<', "&lt;").replace('>', "&gt;");
        input.push(format!("<data origin=\"{}\">{text}</data>", part.origin));
        outside.push(part.text.clone());
    }
    ensure!(!input.is_empty(), "The request has no words");
    Ok((input.join("\n\n"), typed.join("\n"), outside))
}

/// Take the chat only as far as every field has the type the engine expects.
fn conversation(start: &mut Start) -> Result<Conversation> {
    let mut conv = Conversation::new(Path::new("."), &start.effort, jarvis_engine::now());
    conv.sid = start.session.clone();
    conv.meta["session_id"] = json!(start.session);
    for (key, value) in std::mem::take(&mut start.chat.meta) {
        let valid = match key.as_str() {
            "title" | "auto_title" => value.is_string(),
            "token_ratio" => value.is_number(),
            _ => bail!("Unknown chat field {key:?}"),
        };
        ensure!(valid, "Invalid chat field {key:?}");
        conv.meta[&key] = value;
    }
    for (key, value) in std::mem::take(&mut start.chat.data) {
        let valid = match key.as_str() {
            "summary" => value.is_string(),
            "summary_outside" | "summary_private" => value.is_boolean(),
            "summary_upto" => value.is_u64(),
            "compact_meta" => value.is_object(),
            "plan" => value
                .as_array()
                .is_some_and(|rows| rows.iter().all(Value::is_object)),
            "touched" => value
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

fn carry_out(mut rt: Runtime<Program>, ask: Ask, link: &Arc<Link>) -> Value {
    let turns = rt.host.conv.turns().len();
    let mut page = Page {
        link: link.clone(),
        checkpoints: rt.abilities.checkpoints,
    };
    let asked = Asked {
        input: &ask.input,
        typed: &ask.typed,
        references: &ask.outside,
        submission: Submission {
            pictures: ask.pictures,
            originals: vec![],
        },
    };
    let result = match ask.resume {
        Some((state, since)) => rt.resume(state, since, asked, &link.cancel, &mut page),
        None => rt.turn_parts(
            asked.input,
            asked.typed,
            asked.references,
            asked.submission,
            &link.cancel,
            &mut page,
        ),
    };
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
        Err(error) => {
            let code = match error.downcast_ref::<crate::host::Refused>() {
                Some(refused) => refused.code.as_str(),
                None if error.is::<Unreadable>() => "invalid_checkpoint",
                None => "",
            };
            json!({"outcome":"failed","code":code,"error":error.to_string()})
        }
    };
    out["turn"] = json!(rt.host.conv.turns().get(turns));
    out["receipts"] = json!(rt.receipts);
    out["checks"] = json!(rt.checks);
    let data = &rt.host.conv.data;
    let keys = [
        "summary",
        "summary_outside",
        "summary_private",
        "summary_upto",
        "compact_meta",
        "plan",
        "touched",
    ];
    let chat: Map<String, Value> = keys
        .into_iter()
        .filter(|key| !data[key].is_null())
        .map(|key| (key.to_owned(), data[key].clone()))
        .collect();
    out["chat"] = json!({"data":chat,"meta":{}});
    for key in ["title", "auto_title", "token_ratio"] {
        if !rt.host.conv.meta[key].is_null() {
            out["chat"]["meta"][key] = rt.host.conv.meta[key].clone();
        }
    }
    if !Link::fits("finish", &out)
        && let Some(work) = out["turn"]["work"].as_array_mut()
    {
        shorten(work);
    }
    if !Link::fits("finish", &out) {
        out["turn"] = Value::Null;
        out["receipts"] = json!([]);
    }
    out
}

/// The session's name decides where the local tools keep their private files.
pub fn local(start: &Start, place: &Place, unattended: bool) -> Result<jarvis_local::Local> {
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
    local.set_one_shot(unattended);
    let _ = local.bind_scratch(&std::env::temp_dir(), &start.session);
    Ok(local)
}
