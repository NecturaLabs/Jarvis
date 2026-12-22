//! The screen while the people in a call talk to Jarvis (ADR 0078). They ask by voice, so there is
//! nothing to type into: the keys scroll, stop an answer and quit.
use crate::{
    app::App,
    text::{Ink, Row, cells, clean, fit},
};
use crossterm::event::{KeyCode as K, KeyEvent, KeyModifiers as M};
use serde_json::{Value, json};
use std::time::{Duration, Instant};

/// The apps whose sound Jarvis hears, if callers are in control.
pub(crate) fn heard(data: &Value) -> Option<String> {
    let apps = data["callers"].as_array()?.iter();
    let names: Vec<_> = apps
        .filter_map(Value::as_str)
        .map(|name| clean(name).replace(['\n', '\t'], " "))
        .collect();
    Some(names.join(", "))
}

pub(crate) fn key(app: &mut App, key: KeyEvent, height: usize) {
    let ctrl = key.modifiers == M::CONTROL;
    let page = height.saturating_sub(1).max(1) as isize;
    match key.code {
        K::PageUp => app.history.scroll(-page),
        K::PageDown => app.history.scroll(page),
        K::Up => app.history.scroll(-1),
        K::Down => app.history.scroll(1),
        K::End => app.history.follow(),
        K::Char('o') if ctrl => app.history.toggle(None),
        K::Esc => stop(app),
        K::Char('d') if ctrl => app.quit(),
        K::Char('c') if ctrl => {
            if at_work(app) {
                stop(app);
            } else if app.exiting.is_some_and(|until| until > Instant::now()) {
                app.quit();
            } else {
                app.exiting = Some(Instant::now() + Duration::from_secs(2));
            }
        }
        _ => {}
    }
}

/// Whether there is something to stop: Jarvis works on an answer, or says it.
pub(crate) fn at_work(app: &App) -> bool {
    app.busy.is_some() || app.data["speaking"] == true
}
fn stop(app: &mut App) {
    if app.busy.is_some() {
        app.cancel();
    } else if at_work(app) {
        app.data["speaking"] = json!(false);
        app.send(json!({"type":"cancel"}));
    }
}

/// Who is in control comes first and is never left out. The keys follow where there is room.
pub(crate) fn footer(apps: &str, w: usize, exit: bool, busy: bool) -> Row {
    let whole = format!("● Callers in control · hears {apps}");
    let short = format!("● Callers · {apps}");
    let who = if cells(&whole) <= w { whole } else { short };
    let mut row = Row::new(&fit(&who, w), Ink::Danger);
    let (key, does) = if exit {
        ("CTRL+C", " again to exit")
    } else if busy {
        ("ESC", " to stop")
    } else {
        ("CTRL+C", " twice to exit")
    };
    let pad = w.saturating_sub(row.width + cells(key) + cells(does));
    if pad >= 2 {
        row.push(&" ".repeat(pad), Ink::Plain);
        row.push(key, Ink::Plain);
        row.push(does, Ink::Muted);
    }
    row
}
