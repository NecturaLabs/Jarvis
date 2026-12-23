//! Says what the library makes of each case on standard input, one JSON object a line, for a comparison
//! with what Python makes of it.

use std::io::{self, BufRead as _, Write as _};

use jarvis_operations::{Ask, Channel, Front, There, core, groups, offered, web::catalogue};
use jarvis_program::pyjson::dumps;
use serde::Deserialize;
use serde_json::{Map, Value, json};

#[derive(Deserialize)]
struct Case {
    front: Option<Front>,
    channel: Channel,
    coding: bool,
    settings: Map<String, Value>,
    there: There,
    /// Arguments to check, by tool.
    calls: Map<String, Value>,
}

fn main() -> io::Result<()> {
    let mut out = io::stdout().lock();
    for line in io::stdin().lock().lines() {
        let case: Case = serde_json::from_str(&line?)?;
        writeln!(out, "{}", dumps(&told(&case)))?;
    }
    Ok(())
}

fn told(case: &Case) -> Value {
    let Case {
        front,
        channel,
        coding,
        settings,
        there,
        calls,
    } = case;
    let ask = match front {
        Some(front) => Ask::of(*front, *coding, settings, there),
        None => Ask::of_channel(*channel, *coding, settings, there),
    };
    let tools = match offered(&ask) {
        Ok(tools) => tools,
        Err(why) => return json!({"failed": why}),
    };
    let checked = |tool: &str| {
        let found = tools.iter().find(|one| one.name == tool);
        let calls = calls
            .get(tool)
            .and_then(Value::as_array)
            .into_iter()
            .flatten();
        let calls = calls.map(|args| match found.map(|tool| (tool, tool.check(args))) {
            None => Value::Null,
            Some((_, Err(why))) => json!(["refused", why]),
            Some((tool, Ok(args))) => {
                let summary = tool.summary(&args);
                json!([dumps(&args.into()), summary])
            }
        });
        calls.collect::<Vec<_>>()
    };
    let about = |tool: &jarvis_operations::Operation| {
        let mut own: Vec<_> = tool.agent_arguments().collect();
        own.sort_unstable();
        let sorted = |names: &[String]| {
            let mut names = names.to_vec();
            names.sort_unstable();
            names
        };
        let said = json!({
            "schema": tool.schema(),
            "side_effect": tool.side_effect,
            "clamped": sorted(&tool.clamped),
            "hashed": sorted(&tool.hashed),
            "verbatim": sorted(&tool.verbatim),
            "audit_text": tool.audit_text,
            "concurrent": tool.concurrent,
            "contained": tool.contained,
            "sends_out": tool.sends_out,
            "slow": tool.slow,
            "first_note": tool.first_note,
            "in_parts": tool.in_parts,
            "targets": tool.target_arguments(),
            "own": own,
            "tried": checked(&tool.name),
        });
        (tool.name.clone(), said)
    };
    let groups = groups(&tools).into_iter();
    json!({
        "names": tools.iter().map(|tool| tool.name.as_str()).collect::<Vec<_>>(),
        "tools": tools.iter().map(about).collect::<Map<_, _>>(),
        "groups": groups.map(|group| json!([group.name, group.summary, group.tools])).collect::<Vec<_>>(),
        "core": core(&tools).collect::<Vec<_>>(),
        "web": if *front == Some(Front::Web) { catalogue(&tools) } else { Value::Null },
    })
}
