//! The message box: recalling earlier input and typing shell commands.
use super::tests::*;
use super::*;
use crate::{
    draft::Draft,
    text::{Ink, common, lacks_symbols},
};
use crossterm::event::{KeyCode as K, KeyModifiers as M};
use serde_json::json;

fn accept_after_snapshot(app: &mut App, sent: &Value) {
    // The core publishes the shorter queue before it says what it took.
    app.receive(json!({"type":"pending","items":[]}));
    app.receive(json!({"type":"accepted","id":sent["id"],"text":sent["text"]}));
}

#[test]
fn a_message_sent_during_the_work_reaches_the_input_history() {
    let (mut app, rx) = with_recall(json!([]));
    enter(&mut app, "start");
    rx.try_iter().for_each(drop);
    enter(&mut app, "also this");
    let sent = rx.try_recv().unwrap();
    accept_after_snapshot(&mut app, &sent);
    assert_eq!(
        rx.try_recv().unwrap(),
        json!({"type":"input_history","text":"also this"})
    );
    // Only once, and speech still leaves no trace.
    accept_after_snapshot(&mut app, &sent);
    app.receive(json!({"type":"accepted","text":"spoken words"}));
    assert!(rx.try_recv().is_err());
}

#[test]
fn up_recalls_earlier_input_while_jarvis_works() {
    let (mut app, rx) = with_recall(json!(["older", "newer"]));
    enter(&mut app, "start");
    rx.try_iter().for_each(drop);
    app.paste("half a thought");
    for text in ["start", "newer", "older"] {
        key(&mut app, K::Up);
        assert_eq!(app.draft.text, text);
    }
    for text in ["newer", "start", "half a thought"] {
        key(&mut app, K::Down);
        assert_eq!(app.draft.text, text);
    }
    assert!(rx.try_recv().is_err());
}

#[test]
fn the_same_input_twice_is_one_step_back() {
    let (mut app, rx) = with_recall(json!(["older", "again", "again"]));
    enter(&mut app, "again");
    assert_eq!(rx.try_iter().count(), 1, "nothing new to save");
    app.receive(json!({"type":"answer","text":"done"}));
    key(&mut app, K::Up);
    key(&mut app, K::Up);
    assert_eq!(app.draft.text, "older");
}

#[test]
fn an_exclamation_mark_puts_the_box_in_shell_mode() {
    let (mut app, rx) = start();
    let plain = app.frame(80, 24);
    let ink = |frame: &view::Frame, above: bool| {
        let row = if above {
            frame.input.start - 1
        } else {
            frame.input.end
        };
        frame.rows[row].spans[0].ink
    };
    assert_eq!(
        (ink(&plain, true), ink(&plain, false)),
        (Ink::Rule, Ink::Rule)
    );

    app.paste("!");
    let frame = app.frame(80, 24);
    assert_eq!(frame.rows[frame.input.start].text().trim_end(), "!");
    assert_eq!(frame.cursor, Some((frame.input.start, 2)));
    assert_eq!(
        (ink(&frame, true), ink(&frame, false)),
        (Ink::Pink, Ink::Pink)
    );
    assert!(
        frame
            .rows
            .last()
            .unwrap()
            .text()
            .starts_with("! for shell mode")
    );

    app.paste("ls -la");
    let frame = app.frame(80, 24);
    assert_eq!(frame.rows[frame.input.start].text().trim_end(), "! ls -la");
    assert_eq!(frame.cursor, Some((frame.input.start, 8)));
    // The sign is the mode, not a place to type before.
    key(&mut app, K::Home);
    app.paste("sudo ");
    assert_eq!(app.draft.text, "!sudo ls -la");
    key(&mut app, K::Enter);
    assert_eq!(rx.try_recv().unwrap()["text"], "!sudo ls -la");
    let rows = screen(&mut app, 80, 24);
    assert!(
        rows.iter().any(|r| r.trim_end() == "! sudo ls -la"),
        "{rows:?}"
    );
}

#[test]
fn escape_and_backspace_leave_an_empty_shell_mode() {
    for (code, busy) in [(K::Esc, false), (K::Backspace, false), (K::Esc, true)] {
        let (mut app, rx) = start();
        if busy {
            enter(&mut app, "start");
            rx.try_iter().for_each(drop);
        }
        app.paste("!");
        key(&mut app, K::Enter);
        assert_eq!(app.draft.text, "!", "nothing to run yet");
        key(&mut app, code);
        assert!(app.draft.text.is_empty());
        assert!(rx.try_recv().is_err(), "the work goes on");
    }
}

#[test]
fn a_shell_command_waits_for_the_work_to_end() {
    for (code, mods) in [
        (K::Enter, M::NONE),
        (K::Enter, M::CONTROL),
        (K::Char('s'), M::CONTROL),
        (K::Char('q'), M::CONTROL),
    ] {
        let (mut app, rx) = with_recall(json!([]));
        enter(&mut app, "start");
        rx.try_iter().for_each(drop);
        app.paste("!make");
        assert_eq!(app.follow_label(), "ENTER queue after turn");
        modified(&mut app, code, mods);
        let sent = rx.try_recv().unwrap();
        assert_eq!(
            (&sent["type"], &sent["kind"], &sent["text"]),
            (&json!("queue"), &json!("command"), &json!("!make"))
        );
        assert!(rx.try_recv().is_err() && app.draft.text.is_empty());
        app.receive(json!({"type":"answer","text":"done"}));
        accept_after_snapshot(&mut app, &sent);
        let rows = screen(&mut app, 80, 24);
        assert!(rows.iter().any(|r| r.trim_end() == "! make"), "{rows:?}");
        assert_eq!(rx.try_recv().unwrap()["text"], "!make");
    }
}

#[test]
fn shell_output_shows_before_the_reply_to_it() {
    let (mut app, _rx) = start();
    enter(&mut app, "!make");
    app.receive(json!({"type":"shell_output","text":"built **it**"}));
    assert!(app.busy.is_some());
    app.receive(json!({"type":"answer","text":"All built."}));
    let rows = screen(&mut app, 80, 24).join("\n");
    let at = |s: &str| rows.find(s).unwrap_or_else(|| panic!("{s}: {rows}"));
    assert!(at("! make") < at("  ⎿  built **it**"));
    assert!(at("built **it**") < at("● All built."));
}

#[test]
fn up_takes_waiting_messages_out_of_the_queue() {
    let (mut app, rx) = with_recall(json!(["older"]));
    enter(&mut app, "start");
    rx.try_iter().for_each(drop);
    let body = "sample ".repeat(90);
    enter(&mut app, "first");
    app.paste(&body);
    key(&mut app, K::Enter);
    let sent: Vec<_> = rx.try_iter().collect();
    app.receive(json!({"type":"pending","session_id":"fixture","items":sent}));
    assert!(
        screen(&mut app, 80, 24)
            .join("\n")
            .contains("Press up to edit queued messages")
    );
    app.paste("and more");
    key(&mut app, K::Up);
    // One per line, ahead of the draft, and no longer waiting.
    assert_eq!(app.draft.expand(), format!("first\n{}\nand more", body));
    assert!(app.draft.text.contains("[Pasted text"));
    let ids: Vec<_> = rx.try_iter().collect();
    assert_eq!(ids.len(), 2);
    for (event, was) in ids.iter().zip(&sent) {
        assert_eq!(
            (&event["type"], &event["id"]),
            (&json!("recall"), &was["id"])
        );
    }
    app.receive(json!({"type":"pending","session_id":"fixture","items":[]}));
    // Clearing the box drops them, and Up goes back to earlier input.
    app.draft = Draft::default();
    app.edited();
    assert!(!screen(&mut app, 80, 24).join("\n").contains("❯ first"));
    key(&mut app, K::Up);
    assert_eq!(app.draft.text, "start");
}

#[test]
fn a_waiting_command_comes_back_alone_into_an_empty_box() {
    for command in ["/model", "!make"] {
        let (mut app, rx) = with_recall(json!([]));
        enter(&mut app, "start");
        rx.try_iter().for_each(drop);
        enter(&mut app, command);
        let sent = rx.try_recv().unwrap();
        app.paste("typing");
        key(&mut app, K::Up);
        assert_eq!(app.draft.text, "start", "earlier input, not the command");
        key(&mut app, K::Down);
        app.draft = Draft::default();
        app.edited();
        key(&mut app, K::Up);
        assert_eq!(app.draft.text, command);
        let event = rx.try_recv().unwrap();
        assert_eq!(
            (&event["type"], &event["id"]),
            (&json!("recall"), &sent["id"])
        );
        app.receive(json!({"type":"pending","items":[]}));
        // It is an ordinary draft now. Another command can take its place.
        app.draft = Draft::default();
        app.edited();
        enter(&mut app, "/usage");
        assert!(app.panel.is_some(), "{command}");
    }
}

#[test]
fn a_finished_task_list_stays_above_the_reply() {
    let (mut app, _rx) = start();
    enter(&mut app, "Build it");
    let list = |second: &str| {
        json!({"type":"plan","entries":[
            {"content":"Write the page","status":"completed"},
            {"content":"Check the page","status":second}
        ]})
    };
    app.receive(list("in_progress"));
    app.receive(json!({"type":"delta","accepted":true,"text":"Built"}));
    app.receive(list("completed"));
    app.receive(json!({"type":"answer","text":"Built and checked."}));
    let rows = screen(&mut app, 80, 24).join("\n");
    let at = |s: &str| rows.find(s).unwrap_or_else(|| panic!("{s}: {rows}"));
    assert!(at("● Tasks") < at("✓ Write the page"));
    assert!(at("✓ Check the page") < at("● Built and checked."));
    // Told once. The next reply starts without it.
    enter(&mut app, "Thanks");
    app.receive(json!({"type":"answer","text":"Any time."}));
    assert_eq!(
        screen(&mut app, 80, 40)
            .join("\n")
            .matches("● Tasks")
            .count(),
        1
    );

    let (mut app, _rx) = start();
    enter(&mut app, "Build it");
    app.receive(list("in_progress"));
    app.receive(json!({"type":"answer","text":"Partly built."}));
    // An unfinished list is told the same way, with how far it came.
    let rows = screen(&mut app, 80, 24).join("\n");
    assert_eq!(rows.matches("● Tasks(").count(), 1, "{rows}");
}

#[test]
fn scrolling_up_moves_nothing_around_the_message_box() {
    let (mut app, _rx) = start();
    for i in 0..12 {
        enter(&mut app, &format!("Question {i}"));
        app.receive(json!({"type":"answer","text":"An answer."}));
    }
    enter(&mut app, "Build it");
    app.receive(json!({"type":"plan","entries":[{"content":"Only job","status":"in_progress"}]}));
    let below = |app: &mut App| {
        let page = screen(app, 80, 30);
        let at = page.iter().position(|r| r.contains("… (")).unwrap();
        page[at..].join("\n")
    };
    let before = below(&mut app);
    key(&mut app, K::PageUp);
    assert_eq!(below(&mut app), before);
    assert!(screen(&mut app, 80, 30).join("").contains("Jump to bottom"));
}

#[test]
fn a_code_block_is_followed_by_a_blank_line() {
    let rows = crate::text::markdown("Files:\n```\na.ts\n```\n**Checked:**\n- it runs").wrap(
        40,
        "",
        Ink::Plain,
    );
    let lines: Vec<_> = rows.iter().map(|r| r.text().trim().to_owned()).collect();
    let at = lines.iter().position(|l| l == "a.ts").unwrap();
    assert_eq!(lines[at + 1..at + 3], ["", "Checked:"], "{lines:?}");
}

#[test]
fn a_message_read_as_it_was_taken_back_is_not_sent_twice() {
    let (mut app, rx) = with_recall(json!([]));
    enter(&mut app, "start");
    enter(&mut app, "also this");
    let sent = rx.try_iter().last().unwrap();
    key(&mut app, K::Up);
    assert_eq!(app.draft.text, "also this");
    accept_after_snapshot(&mut app, &sent);
    assert!(app.draft.text.is_empty());
    assert!(screen(&mut app, 80, 24).join("\n").contains("❯ also this"));
}

#[test]
fn the_way_back_down_is_a_button_that_counts_new_messages() {
    let (mut app, _rx) = start();
    for i in 0..12 {
        enter(&mut app, &format!("Question {i}"));
        app.receive(json!({"type":"answer","text":"An answer."}));
    }
    screen(&mut app, 80, 24);
    key(&mut app, K::PageUp);
    let button = |app: &mut App| {
        let frame = app.frame(80, 24);
        let spans = frame.rows.iter().flat_map(|row| &row.spans);
        let label = spans
            .filter(|s| s.ink == Ink::Button)
            .map(|s| s.text.clone());
        label.collect::<String>()
    };
    assert_eq!(button(&mut app), " Jump to bottom (Ctrl+End) ↓ ");
    for label in ["1 new message", "2 new messages"] {
        app.receive(json!({"type":"message","text":"Still working."}));
        app.receive(json!({"type":"tool","name":"list_files","outcome":"ok"}));
        assert_eq!(button(&mut app), format!(" {label} (Ctrl+End) ↓ "));
    }
    modified(&mut app, K::End, M::CONTROL);
    assert_eq!(button(&mut app), "");
}

#[test]
fn old_consoles_get_symbols_their_font_has() {
    let own = "❯›↪●✻✽✶✢⎿╰╭╮╯✓☑□☐▁▏▎▍▋▊▉↕…—×�";
    let shown = common(own);
    // One cell each, so nothing moves.
    assert_eq!(shown.chars().count(), own.chars().count());
    assert_eq!(crate::text::cells(&shown), crate::text::cells(own));
    assert!(
        shown.chars().all(|c| " >*└┌┐┘√o_│█|.-x?".contains(c)),
        "{shown}"
    );
    assert_eq!(common("abc é ─ → ■"), "abc é ─ → ■");
    let lacks = |windows, set: &[(&str, &str)]| {
        lacks_symbols(windows, |name| {
            let value = set.iter().find(|(key, _)| *key == name);
            value.map(|(_, value)| (*value).to_owned())
        })
    };
    assert!(lacks(true, &[]) && lacks(false, &[("TERM", "linux")]));
    assert!(!lacks(true, &[("WT_SESSION", "1")]));
    assert!(!lacks(true, &[("TERM", "xterm-256color")]));
    assert!(!lacks(false, &[("TERM", "xterm-kitty")]) && !lacks(false, &[]));
}

#[test]
fn a_request_stopped_before_anything_came_of_it_is_a_draft_again() {
    let (mut app, _rx) = with_recall(json!([]));
    enter(&mut app, "First question");
    app.receive(json!({"type":"answer","text":"First answer."}));
    let body = "sample ".repeat(90).trim_end().to_owned();
    app.paste("Read this: ");
    app.paste(&body);
    let sent = app.draft.expand();
    key(&mut app, K::Enter);
    app.receive(
        json!({"type":"tool","name":"web_search","outcome":"cancelled","label":"Web search"}),
    );
    app.paste("newer");
    key(&mut app, K::Esc);
    app.receive(json!({"type":"answer","text":"","cancelled":true,"restore":true}));
    assert!(app.busy.is_none());
    assert_eq!(app.draft.expand(), format!("{sent}\nnewer"));
    let rows = screen(&mut app, 80, 30).join("\n");
    let transcript = rows.split("Read this").next().unwrap();
    assert!(transcript.contains("First answer."), "{rows}");
    assert_eq!(rows.matches("Read this").count(), 1, "{rows}");
    assert!(
        !rows.contains("Web search") && !rows.contains("Interrupted"),
        "{rows}"
    );
}

#[test]
fn a_stopped_request_with_finished_work_stays_in_the_conversation() {
    let (mut app, _rx) = start();
    enter(&mut app, "Build it");
    app.receive(json!({"type":"tool","name":"write_file","outcome":"ok","label":"Write"}));
    key(&mut app, K::Esc);
    app.receive(json!({"type":"answer","text":"","cancelled":true,"restore":false}));
    assert!(app.draft.text.is_empty());
    let rows = screen(&mut app, 80, 24).join("\n");
    assert!(
        rows.contains("❯ Build it") && rows.contains("Interrupted"),
        "{rows}"
    );
}
