//! Line-oriented alternative for redirected output and screen readers.
use crate::{
    app::{App, help},
    draft::{Draft, large},
    field,
    input::session_title,
    menu::{Action, Config, Picker},
    status::banner,
    text::{clean, masked},
};
use serde_json::{Value, json};
use std::{
    io::{self, BufRead, Write},
    sync::mpsc::{Receiver, Sender},
};

fn input(
    reader: &mut impl BufRead,
    out: &mut impl Write,
    prompt: &str,
) -> io::Result<Option<String>> {
    write!(out, "{prompt}")?;
    out.flush()?;
    let mut line = String::new();
    if reader.read_line(&mut line)? == 0 {
        Ok(None)
    } else {
        Ok(Some(clean(line.trim())))
    }
}

fn choose(
    reader: &mut impl BufRead,
    out: &mut impl Write,
    items: Vec<String>,
) -> io::Result<usize> {
    for item in items {
        writeln!(out, "{item}")?;
    }
    Ok(input(reader, out, "Choice (0 cancels) > ")?
        .and_then(|s| s.parse().ok())
        .unwrap_or(0))
}

fn pick(
    event: &Value,
    reader: &mut impl BufRead,
    out: &mut impl Write,
    interactive: bool,
) -> io::Result<Action> {
    let picker = Picker::request(event);
    if picker.approval() && (!interactive || picker.title.trim().is_empty()) {
        writeln!(out, "Approval declined. Interactive review is required.")?;
        return Ok(picker.decline());
    }
    let n = choose(reader, out, picker.plain())?;
    Ok(picker.number(n))
}

fn transcript(app: &App, out: &mut impl Write) -> io::Result<()> {
    for row in app.history.plain(field(&app.data, "time_format")) {
        writeln!(out, "{row}")?;
    }
    Ok(())
}

pub(crate) fn run(
    initial: Value,
    tx: Sender<Value>,
    rx: Receiver<Value>,
    mut reader: impl BufRead,
    mut out: impl Write,
    interactive: bool,
) -> io::Result<()> {
    let mut app = App::new(initial, tx);
    app.data["plain"] = json!(true);
    for line in banner(&app.data, 160) {
        writeln!(out, "{}", line.text())?;
    }
    // The core cannot start the first turn until it has checked the folder.
    // Never mistake the number typed for this prompt for a chat submission.
    while app.data["trusted"] == false {
        let Ok(event) = rx.recv() else { return Ok(()) };
        match field(&event, "type") {
            "approval" => {
                app.act(pick(&event, &mut reader, &mut out, interactive)?);
                if !interactive || app.done {
                    return Ok(());
                }
            }
            "status" => app.receive(event),
            "notice" => writeln!(out, "{}", clean(field(&event, "text")))?,
            "error" => {
                writeln!(out, "Error: {}", clean(field(&event, "text")))?;
                return Ok(());
            }
            "exit" => return Ok(()),
            _ => {}
        }
    }
    transcript(&app, &mut out)?;
    if app.data["starting_wake"] == true {
        while let Ok(event) = rx.recv() {
            match field(&event, "type") {
                "notice" => {
                    writeln!(out, "{}", clean(field(&event, "text")))?;
                    if event["disclosure"].is_string() {
                        out.flush()?;
                        if interactive {
                            app.send(json!({"type":"displayed","id":event["disclosure"]}));
                        } else {
                            app.send(json!({"type":"cancel"}));
                        }
                        break;
                    }
                }
                "error" => {
                    writeln!(out, "Error: {}", clean(field(&event, "text")))?;
                    break;
                }
                "exit" => return Ok(()),
                "status" => app.receive(event),
                "picker" | "approval" => app.act(pick(&event, &mut reader, &mut out, interactive)?),
                _ => {}
            }
        }
    }
    let mut trailing_idle = false;
    while let Some(mut text) = input(&mut reader, &mut out, "You > ")? {
        let mut persist = interactive;
        let mut original = Draft::default();
        original.insert(&text);
        match text.as_str() {
            "" => continue,
            "/exit" => break,
            "/rename" => {
                let Some(name) = input(&mut reader, &mut out, "Session name > ")? else {
                    break;
                };
                let title = session_title(&name);
                if title.is_empty() {
                    continue;
                }
                persist &= !large(&name);
                text = format!("/rename {title}");
                original = Draft::default();
                original.insert(&text);
            }
            "/help" => {
                writeln!(out, "{}", help(&app.data))?;
                if interactive {
                    app.remember(original);
                }
                continue;
            }
            "/steps" => {
                if interactive {
                    app.remember(original);
                }
                if app.history.steps.is_empty() {
                    writeln!(out, "No tool results in the last turn.")?;
                    continue;
                }
                let picker =
                    Picker::steps(app.history.steps.iter().map(|(s, _)| s.clone()).collect());
                let n = choose(&mut reader, &mut out, picker.plain())?;
                if let Action::Step(i) = picker.number(n) {
                    let (title, detail) = &app.history.steps[i];
                    writeln!(out, "{title}")?;
                    for (n, line) in detail.lines().enumerate() {
                        writeln!(out, "{:>4}  {line}", n + 1)?;
                    }
                }
                continue;
            }
            "/config" | "/options" => {
                let mut panel = Config::new(1);
                let cmd = loop {
                    let n = choose(&mut reader, &mut out, panel.plain(&app.data))?;
                    match panel.number(n, &app.data) {
                        Action::Stay => continue,
                        Action::Submit(cmd) => break Some(cmd),
                        Action::Fetch(cmd) => break Some(cmd.to_owned()),
                        _ => break None,
                    }
                };
                let Some(command) = cmd else {
                    continue;
                };
                text = command;
            }
            _ => {}
        }
        let report = match text.as_str() {
            "/usage" => Some(2),
            "/status" => Some(0),
            _ => None,
        };
        let slash = text.starts_with('/');
        if !slash {
            app.history.steps.clear();
        }
        app.send(json!({"type":"submit","text":text}));
        if persist {
            app.remember(original);
        }
        let mut partial = String::new();
        let mut started = false;
        while !app.done {
            let Ok(event) = rx.recv() else {
                return Ok(());
            };
            let kind = field(&event, "type");
            let text = field(&event, "text");
            match kind {
                "exit" => return Ok(()),
                "approval" | "picker" => {
                    app.act(pick(&event, &mut reader, &mut out, interactive)?);
                }
                "status" => {
                    if event["background"] == true {
                        app.receive(event);
                        continue;
                    }
                    started |= event["busy"] == true;
                    // A previous slash command can leave an idle notification
                    // in the channel. Never consume it as the next report.
                    let idle = event["busy"] == false;
                    let stale = idle && !started && trailing_idle;
                    let replace = event["history"].is_array();
                    if idle || started {
                        trailing_idle = false;
                    }
                    let finished = !stale
                        && match report {
                            Some(2) => {
                                event["usage"].is_object() || event["usage_text"].is_string()
                            }
                            Some(_) => {
                                event["status_text"].is_string() || event["session_id"].is_string()
                            }
                            None if slash => event["busy"] != true,
                            None => idle,
                        };
                    app.receive(event);
                    if replace {
                        transcript(&app, &mut out)?;
                    }
                    if finished && let Some(tab) = report {
                        for row in crate::status::panel(&app.data, tab, 80) {
                            writeln!(out, "{}", row.text())?;
                        }
                    }
                    if finished {
                        trailing_idle = slash && !idle;
                        if !partial.is_empty() {
                            writeln!(out, "Jarvis > {}", clean(&partial))?;
                        }
                        break;
                    }
                }
                "delta" if event["accepted"] == true => {
                    started = true;
                    partial.push_str(text);
                }
                "progress" => {
                    started = true;
                    if event["phase"] == "compacting" {
                        writeln!(out, "Compacting conversation…")?;
                    }
                }
                "compacted" => writeln!(
                    out,
                    "Compacted conversation. {}",
                    masked(field(&event, "summary"))
                )?,
                "notice" => {
                    writeln!(out, "{}", clean(text))?;
                    if event["disclosure"].is_string() {
                        out.flush()?;
                        if interactive {
                            app.send(json!({"type":"displayed","id":event["disclosure"]}));
                        } else {
                            app.send(json!({"type":"cancel"}));
                        }
                    }
                    if slash && kind == "notice" {
                        trailing_idle = true;
                        break;
                    }
                }
                "plan" => {
                    for item in event["entries"].as_array().into_iter().flatten() {
                        writeln!(
                            out,
                            "{}  {}",
                            clean(field(item, "status")),
                            masked(field(item, "content"))
                        )?;
                    }
                }
                "tool" => {
                    started = true;
                    writeln!(out, "Tool > {}", masked(text))?;
                    app.history.tool(text, field(&event, "detail"));
                }
                "error" => {
                    if !partial.is_empty() {
                        writeln!(
                            out,
                            "Jarvis > {}\nInterrupted · partial reply",
                            clean(&partial)
                        )?;
                    }
                    writeln!(out, "Error: {}", clean(text))?;
                    break;
                }
                "answer" => {
                    let answer = if text.is_empty() { &partial } else { text };
                    if !answer.is_empty() {
                        writeln!(out, "Jarvis > {}", clean(answer))?;
                    }
                    if event["cancelled"] == true {
                        writeln!(
                            out,
                            "{}",
                            if answer.is_empty() {
                                "Cancelled."
                            } else {
                                "Interrupted · partial reply"
                            }
                        )?;
                    }
                    break;
                }
                _ => {}
            }
            out.flush()?;
        }
        if app.done {
            break;
        }
    }
    app.quit();
    out.flush()
}
