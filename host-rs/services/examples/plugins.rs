//! Does one thing with the plugins of a made-up home, for tests that set the clock and the largest
//! size of a repository, which `jarvisctl plugins` does not let anyone do.
//!
//! It is asked with one JSON object on its standard input and answers with one: `answer` or `error`,
//! the `events` for the audit log, and what it said to people (`out`, `err`).

use std::{cell::RefCell, collections::HashMap, env, error::Error, io, path::Path};

use jarvis_services::{
    Place,
    lifecycle::Talk,
    plugins::{self, Change, Downloads, Trouble, With},
    runner::Runner,
    steps::Steps,
};
use jarvis_settings::folders::Folders;
use serde::Deserialize;
use serde_json::{Map, Value, json};

#[derive(Deserialize)]
struct Asked {
    does: String,
    /// The settings, as far as the plugins need them.
    values: Map<String, Value>,
    /// The time, in seconds.
    clock: Option<f64>,
    most_bytes: Option<u64>,
    #[serde(default)]
    update: bool,
    only: Option<String>,
    #[serde(default)]
    accept: String,
    /// The newest event of each repository.
    #[serde(default)]
    last: HashMap<String, Map<String, Value>>,
}

#[derive(Default)]
struct Heard {
    out: String,
    err: String,
}

impl Talk for Heard {
    fn line(&mut self, line: &str) {
        self.out += &format!("{line}\n");
    }

    fn warn(&mut self, line: &str) {
        self.err += &format!("jarvis: {line}\n");
    }
}

fn main() -> Result<(), Box<dyn Error>> {
    let asked: Asked = serde_json::from_reader(io::stdin())?;
    let folders = Folders::of_user().ok_or("no home folder")?;
    let python = env::args().next().ok_or("no name")?;
    let place = Place::new(&folders, false, Path::new(&python)).ok_or("a path is no text")?;
    let events = RefCell::new(Vec::new());
    let mut heard = Heard::default();
    let did = answer(&asked, &place, &events, &mut heard);
    let mut told = match did {
        Ok(answer) => json!({"answer": answer}),
        Err(why) => json!({"error": why.to_string()}),
    };
    told["events"] = events.into_inner().into();
    told["out"] = heard.out.into();
    told["err"] = heard.err.into();
    println!("{told}");
    Ok(())
}

fn answer(
    asked: &Asked,
    place: &Place,
    events: &RefCell<Vec<Value>>,
    heard: &mut Heard,
) -> Result<Value, Trouble> {
    let values = &asked.values;
    let mut ways = Runner::new(place)?;
    let audit = |_: &str, event: Map<String, Value>| events.borrow_mut().push(event.into());
    match &*asked.does {
        "notes" => return Ok(plugins::notes(place, values, &mut ways, &asked.last).into()),
        "names" => return Ok(plugins::repositories(values).into()),
        "update_all" => {
            let mut steps = Steps {
                place,
                ways: &mut ways,
                talk: heard,
                audit: &audit,
                quiet: false,
            };
            let done = plugins::of_update(&mut steps, values);
            return done.map(|()| Value::Null).map_err(|_| Trouble::Stopped);
        }
        _ => {}
    }
    let mut with = With::now(place, values, &mut ways, &audit);
    let clock = || asked.clock.unwrap_or_default();
    if asked.clock.is_some() {
        with.clock = &clock;
    }
    with.most_bytes = asked.most_bytes.unwrap_or(with.most_bytes);
    if asked.does == "review" {
        if let Some(why) = plugins::is_wrong(asked.only.as_deref(), &asked.accept) {
            return Err(Trouble::Because(why));
        }
        let rows = Downloads::begin(with)?.review(asked.only.as_deref(), &asked.accept)?;
        return Ok(json!(rows));
    }
    let changes = Downloads::begin(with)?.sync(asked.update)?;
    Ok(changes.iter().map(as_json).collect())
}

fn as_json(change: &Change) -> Value {
    json!({
        "name": change.name,
        "action": change.action.name(),
        "before": change.before,
        "after": change.after,
        "error": change.error,
        "files": change.delta.files,
        "skill_files": change.delta.guides,
        "new_sources": change.delta.sources,
        "until": change.until,
        "repeat": change.repeat,
        "line": change.line(),
    })
}
