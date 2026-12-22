use super::*;
use crate::tests::{ctrl, enter, key, modified, screen};
use crossterm::event::{KeyCode as K, KeyModifiers as M};
use serde_json::json;
use std::sync::mpsc::channel;

fn start(apps: &[&str]) -> (App, Receiver<Value>) {
    let (tx, rx) = channel();
    let data = json!({"version":"0.1","build":1446,"date":"14/12/2026","model":"jarvis","session_id":"fixture",
        "mode":"ask","callers":apps});
    (App::new(data, tx), rx)
}
fn sent(rx: &Receiver<Value>) -> Vec<Value> {
    rx.try_iter().collect()
}

#[test]
fn the_last_line_always_says_that_callers_are_in_control_and_which_apps_are_heard() {
    let (mut app, _rx) = start(&["Discord"]);
    for busy in [false, true] {
        if busy {
            app.receive(json!({"type":"accepted","text":"what time is it"}));
            app.receive(json!({"type":"status","busy":true}));
        }
        for (w, h) in [(172, 54), (80, 24), (80, 12), (40, 18), (28, 5), (24, 2)] {
            let rows = screen(&mut app, w, h);
            let last = &rows[h - 1];
            assert!(
                last.contains("Callers") && last.contains("Discord"),
                "{w}x{h}: {last}"
            );
            // No box to type into (a question that was asked has the same mark), no permission mode.
            assert!(
                !rows
                    .iter()
                    .any(|row| (row.starts_with('❯') && !busy) || row.contains("SHIFT+TAB"))
            );
            assert!(app.frame(w, h).cursor.is_none());
        }
        let last = screen(&mut app, 80, 24).pop().unwrap();
        assert!(
            last.starts_with("● Callers in control · hears Discord"),
            "{last}"
        );
        assert!(
            last.ends_with(if busy {
                "ESC to stop"
            } else {
                "CTRL+C twice to exit"
            }),
            "{last}"
        );
    }
    let top = screen(&mut app, 80, 24);
    assert!(top[2].contains("Hears: Discord") && !top.iter().any(|row| row.contains("Folder")));
    // A name from the settings cannot write to the terminal or start a line of its own.
    let (mut app, _rx) = start(&["Dis\x1b[2Jcord", "b\nc"]);
    assert!(screen(&mut app, 80, 24)[23].contains("hears Discord, b c"));
}

#[test]
fn nothing_can_be_typed_pasted_or_switched() {
    let (mut app, rx) = start(&["Discord"]);
    for busy in [false, true] {
        app.receive(json!({"type":"status","busy":busy}));
        for text in ["hello", "/mode yolo", "/resume", "!ls", "/quit"] {
            enter(&mut app, text);
            text.chars().for_each(|c| key(&mut app, K::Char(c)));
            key(&mut app, K::Enter);
            modified(&mut app, K::Enter, M::CONTROL);
        }
        modified(&mut app, K::BackTab, M::SHIFT);
        for c in ['g', 'v', 's', 'q', 'x', 'r'] {
            ctrl(&mut app, c);
        }
        app.local(crate::platform::Local::Text("pasted".into()));
        assert_eq!(sent(&rx), [] as [Value; 0]);
        assert!(app.draft.text.is_empty() && !app.done);
        assert_eq!(app.data["mode"], "ask");
    }
}

#[test]
fn a_question_with_choices_opens_no_menu_that_nobody_could_answer() {
    let (mut app, _rx) = start(&["Discord"]);
    let question = "Which one?\n1. The first (Recommended)\n2. The second\n3. The third";
    app.receive(json!({"type":"status","busy":true}));
    app.receive(json!({"type":"answer","text":question}));
    assert!(app.panel.is_none());
}

#[test]
fn the_keys_scroll_stop_an_answer_and_quit() {
    let (mut app, rx) = start(&["Discord"]);
    let text: String = (1..60).map(|n| format!("line {n}\n\n")).collect();
    app.receive(json!({"type":"answer","text":text}));
    let shown = |app: &mut App| screen(app, 80, 24).join("\n");
    assert!(shown(&mut app).contains("line 59"));
    for (code, hidden) in [
        (K::PageUp, true),
        (K::End, false),
        (K::Up, true),
        (K::PageDown, false),
    ] {
        (0..4).for_each(|_| key(&mut app, code));
        assert_eq!(!shown(&mut app).contains("line 59"), hidden, "{code:?}");
    }
    key(&mut app, K::Esc); // nothing to stop
    assert!(sent(&rx).is_empty());
    for stop in [K::Esc, K::Char('c')] {
        app.receive(json!({"type":"status","busy":true}));
        let mods = if stop == K::Esc { M::NONE } else { M::CONTROL };
        modified(&mut app, stop, mods);
        modified(&mut app, stop, mods);
        assert_eq!(sent(&rx), [json!({"type":"cancel"})]);
        app.receive(json!({"type":"answer","text":"","cancelled":true}));
        assert!(!app.done);
    }
    // An answer that is being said is stopped the same way, though the work on it is over.
    for stop in [K::Esc, K::Char('c')] {
        app.receive(json!({"type":"status","speaking":true}));
        assert!(screen(&mut app, 80, 24)[23].ends_with("ESC to stop"));
        let mods = if stop == K::Esc { M::NONE } else { M::CONTROL };
        modified(&mut app, stop, mods);
        assert_eq!(sent(&rx), [json!({"type":"cancel"})]);
        assert!(screen(&mut app, 80, 24)[23].ends_with("CTRL+C twice to exit"));
        app.receive(json!({"type":"status","speaking":false}));
        key(&mut app, K::Esc);
        assert!(sent(&rx).is_empty());
    }
    ctrl(&mut app, 'c');
    assert!(!app.done);
    assert!(screen(&mut app, 80, 24)[23].ends_with("CTRL+C again to exit"));
    ctrl(&mut app, 'c');
    assert!(app.done);
    assert_eq!(sent(&rx), [json!({"type":"exit"})]);
}
