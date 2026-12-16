//! Line-oriented alternative for redirected output and screen readers.
use crate::{
    app::{App, help},
    field,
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

pub(crate) fn run(
    initial: Value,
    tx: Sender<Value>,
    rx: Receiver<Value>,
    mut reader: impl BufRead,
    mut out: impl Write,
    interactive: bool,
) -> io::Result<()> {
    let mut app = App::new(initial, tx);
    for line in banner(&app.data, 160) {
        writeln!(out, "{}", line.text())?;
    }
    for row in app.history.permanent(100, field(&app.data, "time_format")) {
        writeln!(out, "{}", row.text())?;
    }
    while let Some(mut text) = input(&mut reader, &mut out, "❯ ")? {
        match text.as_str() {
            "" => continue,
            "/exit" => break,
            "/help" => {
                writeln!(out, "{}", help(&app.data))?;
                continue;
            }
            "/steps" => {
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
                        writeln!(out, "{:>4} │ {line}", n + 1)?;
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
        let mut partial = String::new();
        while !app.done {
            let Ok(event) = rx.recv() else {
                return Ok(());
            };
            let kind = field(&event, "type");
            let text = field(&event, "text");
            match kind {
                "exit" => return Ok(()),
                "approval" | "picker" => {
                    let picker = Picker::request(&event);
                    let answer = if picker.approval() && !interactive {
                        writeln!(out, "Approval declined. Interactive input is required.")?;
                        picker.decline()
                    } else {
                        let n = choose(&mut reader, &mut out, picker.plain())?;
                        picker.number(n)
                    };
                    app.act(answer);
                }
                "status" => {
                    let finished = slash || event["busy"] == false;
                    app.receive(event);
                    if let Some(tab) = report {
                        for row in crate::status::panel(&app.data, tab, 80) {
                            writeln!(out, "{}", row.text())?;
                        }
                    }
                    if finished {
                        break;
                    }
                }
                "delta" => partial.push_str(text),
                "progress" | "notice" => {
                    writeln!(out, "· {}", clean(text))?;
                    if slash && kind == "notice" {
                        break;
                    }
                }
                "tool" => {
                    writeln!(out, "▸ {}", masked(text))?;
                    app.history.tool(text, field(&event, "detail"));
                }
                "error" => {
                    if !partial.is_empty() {
                        writeln!(out, "● {}\n· Interrupted · partial reply", clean(&partial))?;
                    }
                    writeln!(out, "Error: {}", clean(text))?;
                    break;
                }
                "answer" => {
                    let answer = if text.is_empty() { &partial } else { text };
                    if !answer.is_empty() {
                        writeln!(out, "● {}", clean(answer))?;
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
