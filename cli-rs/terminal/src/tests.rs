use super::*;
use crate::{
    draft::Draft,
    history::{History, Role, retime, timing},
    text::{cells, fit, markdown, web_url},
};
use crossterm::event::{
    KeyCode as K, KeyEvent, KeyModifiers as M, MouseButton, MouseEvent, MouseEventKind as Mouse,
};
use serde_json::json;
use std::sync::mpsc::channel;

fn start() -> (App, Receiver<Value>) {
    let (tx, rx) = channel();
    (
        App::new(
            json!({"version":"0.1","build":1446,"date":"14/12/2026","folder":"demo","model":"jarvis","title":"Notes","session_id":"fixture","mode":"ask"}),
            tx,
        ),
        rx,
    )
}

fn key(app: &mut App, code: K) {
    modified(app, code, M::NONE);
}
fn modified(app: &mut App, code: K, mods: M) {
    app.key(KeyEvent::new(code, mods), 80, 10);
}
fn ctrl(app: &mut App, c: char) {
    modified(app, K::Char(c), M::CONTROL);
}
fn enter(app: &mut App, text: &str) {
    app.paste(text);
    key(app, K::Enter);
}
fn screen(app: &mut App, w: usize, h: usize) -> Vec<String> {
    let frame = app.frame(w, h);
    assert_eq!(frame.rows.len(), h);
    if let Some((y, x)) = frame.cursor {
        assert!(x < w && y < h);
    }
    frame
        .rows
        .iter()
        .map(|row| {
            let s = row.text();
            assert!(cells(&s) <= w, "{s:?} exceeds {w} at height {h}");
            s
        })
        .collect()
}

#[test]
fn resize_matrix_keeps_one_prompt_rules_and_status() {
    let (mut app, _rx) = start();
    app.paste("abcd界e\u{301} 👩‍💻");
    for (w, h) in [(172, 54), (28, 5), (40, 18), (80, 12), (170, 45)] {
        let rows = screen(&mut app, w, h);
        assert!(rows[h - 1].contains("Ask"));
        assert!(rows.iter().any(|line| line.starts_with("❯ abcd界")));
        assert_eq!(
            rows.iter().filter(|s| s.starts_with('─')).count(),
            if h >= 6 { 2 } else { 0 }
        );
        if h >= 12 {
            assert!(rows[0].contains("Version: b1446 (14/12/2026)"));
            assert!(rows[1].contains("Model: jarvis (High Effort)"));
            assert!(rows[h - 4].contains("Notes"));
            assert_eq!(rows[3], "▁".repeat(w));
        }
    }
    app.receive(json!({"type":"status","update_target":"b1503"}));
    assert!(screen(&mut app, 80, 12)[0].contains("(b1446 > b1503)"));
}

#[test]
fn controls_and_hidden_links_are_not_executable_content() {
    assert_eq!(
        clean("plain\x1b[2J\x1b[31mred\x1b[m\u{202e}\u{7}\x1b]52;x;aaa\x07"),
        "plainred"
    );
    assert_eq!(clean("a\tb\nc\r\u{90}"), "a\tb\nc");
    assert!(!markdown("&#27;[31m").text().contains('\x1b'));
    for url in [
        "file:///demo",
        "javascript:1",
        "https://user@example.org",
        "https://a:0",
        "https://a.org:\u{39}99999",
        "https://a\\b",
        "https://a.org/\n",
        "https:///x",
    ] {
        assert!(web_url(url).is_none(), "{url}");
    }
    let body = markdown("[example.org](https://example.net/real) [docs](https://host.internal)");
    assert!(body.text().contains("https://example.net/real"));
    assert!(body.link(3).is_none());
    assert!(body.text().contains("https://host.internal"));
    let link = "https://example.org/wiki/Function_(test)";
    let body = markdown(&format!("Read [Docs]({link}) and ({link})."));
    assert_eq!(body.link(5).as_deref(), Some(link));
    let lines = body.wrap(13, "● ", Ink::Cyan);
    assert_eq!(lines.last().unwrap().link(3).as_deref(), Some(link));
}

#[test]
fn markdown_content_reflows_and_preserves_numeric_operators() {
    let s = "*Cost* **7*4 + 3*5** = 43. 2**3 + 4**5. `7*4 + 3*5`";
    assert_eq!(
        markdown(s).text(),
        "Cost 7*4 + 3*5 = 43. 2**3 + 4**5. 7*4 + 3*5"
    );
    let text = markdown("**Results**\n- alpha\n- beta\n\n```txt\nfile.txt\n```").text();
    assert!(text.contains("Results\n• alpha\n• beta"));
    assert!(text.contains("file.txt"));
    assert_eq!(fit("字字字", 5), "字字…");
    assert_eq!(fit("👩‍💻abc", 3), "👩‍💻…");
}

#[test]
fn graphemes_and_selection_survive_busy_handoff() {
    let (mut app, _rx) = start();
    enter(&mut app, "question");
    app.paste("ab👩‍💻e\u{301}");
    key(&mut app, K::Backspace);
    assert_eq!(app.draft.text, "ab👩‍💻");
    modified(&mut app, K::Left, M::SHIFT);
    assert_eq!(&app.draft.text[app.draft.range()], "👩‍💻");
    app.receive(json!({"type":"answer","text":"done"}));
    modified(&mut app, K::Enter, M::ALT);
    assert_eq!(app.draft.text, "ab\n");
    key(&mut app, K::Char('界'));
    let editor = app.draft.layout(6);
    assert_eq!(editor.hit(1, 3), 3);
    assert_eq!(editor.cursor, (1, 4));
}

#[test]
fn marker_ownership_survives_cancel_and_history_but_never_retyping() {
    let (mut app, rx) = start();
    enter(&mut app, "draft");
    assert_eq!(rx.recv().unwrap(), json!({"type":"submit","text":"draft"}));
    let text = "line\n".repeat(54);
    app.paste("before ");
    app.paste(&text);
    app.paste("after");
    let shown = "before [Pasted text #1 +54 lines]after";
    assert_eq!(app.draft.text, shown);
    key(&mut app, K::Esc);
    assert_eq!(rx.recv().unwrap(), json!({"type":"cancel"}));
    app.receive(json!({"type":"answer","text":""}));
    key(&mut app, K::Enter);
    assert_eq!(rx.recv().unwrap()["text"], format!("before {text}after"));
    app.receive(json!({"type":"answer","text":"ok"}));
    key(&mut app, K::Up);
    assert_eq!(app.draft.text, shown);
    for _ in 0..6 {
        key(&mut app, K::Backspace);
    }
    assert_eq!(app.draft.text, "before ");
    app.paste("[Pasted text #1 +54 lines]");
    assert_eq!(app.draft.expand(), "before [Pasted text #1 +54 lines]");
}

#[test]
fn marker_positions_shift_and_partial_edits_detach_payloads() {
    let mut d = Draft::default();
    let mut serial = 0;
    d.paste(&"p".repeat(501), &mut serial);
    d.move_to(0, false);
    d.insert("word ");
    assert_eq!(d.expand(), format!("word {}", "p".repeat(501)));
    let old = d.text.clone();
    d.replace(6..7, "P");
    assert_eq!(d.text, old);
    assert_eq!(d.expand(), old);
    d.move_to(0, false);
    d.paste(&"q".repeat(504), &mut serial);
    assert_eq!(d.expand(), format!("{}{old}", "q".repeat(504)));
}

#[test]
fn only_deliberate_media_pastes_attach_and_labels_do_not_become_text() {
    let mut d = Draft::default();
    let mut n = 0;
    d.insert("Describe ");
    d.attach(json!({"path":"one.png"}), false, 50, &mut n)
        .unwrap();
    d.attach(json!({"path":"two.mp4"}), true, 50, &mut n)
        .unwrap();
    assert!(d.attach(json!({}), true, 20, &mut n).is_err());
    assert_eq!(
        d.message("submit"),
        json!({"type":"submit","text":"Describe","attachments":[{"path":"one.png"},{"path":"two.mp4"}]})
    );
    d.delete(true, false);
    d.delete(true, false);
    d.insert("[Image #1]");
    assert!(!d.has_media());
    assert_eq!(d.expand(), "Describe [Image #1]");
    assert!(draft::media_path("open /a.png").is_none());
    assert!(draft::media_path("file://example.org/file.png").is_none());
    #[cfg(unix)]
    assert_eq!(
        draft::media_path("file:///work/one%20two.PNG").unwrap().0["path"],
        "/work/one two.PNG"
    );
}

#[test]
fn never_execute_commands_or_send_media_as_followups() {
    let (mut app, rx) = start();
    enter(&mut app, "task");
    rx.recv().unwrap();
    for body in [
        format!("!echo {}", "s".repeat(502)),
        "/clear".into(),
        "sudo -S example".into(),
    ] {
        app.paste(&body);
        ctrl(&mut app, 'q');
        ctrl(&mut app, 's');
        key(&mut app, K::Enter);
        assert!(rx.try_recv().is_err());
        assert_eq!(app.draft.expand(), body);
        app.draft = Draft::default();
    }
    app.draft.attach(json!({}), false, 1, &mut 0).unwrap();
    key(&mut app, K::Enter);
    assert!(rx.try_recv().is_err());
    assert!(app.follow_label().contains("Attachment"));
    app.receive(json!({"type":"answer","text":"done"}));
    app.draft.move_to(0, false);
    app.paste("/help ");
    key(&mut app, K::Enter);
    assert!(rx.try_recv().is_err());
    assert!(app.draft.has_media());
}

#[test]
fn followup_queue_edit_and_interrupt_are_ordered() {
    let (mut app, rx) = start();
    enter(&mut app, "first");
    rx.recv().unwrap();
    enter(&mut app, "adjust");
    assert_eq!(rx.recv().unwrap(), json!({"type":"steer","text":"adjust"}));
    app.receive(json!({"type":"accepted","text":"adjust"}));
    app.paste("later");
    ctrl(&mut app, 'q');
    assert_eq!(rx.recv().unwrap()["type"], "queue");
    key(&mut app, K::Up);
    assert_eq!(rx.recv().unwrap()["type"], "recall");
    assert_eq!(app.draft.text, "later");
    app.paste("!");
    ctrl(&mut app, 'q');
    rx.recv().unwrap();
    app.paste("now");
    ctrl(&mut app, 'x');
    ctrl(&mut app, 's');
    let event = rx.recv().unwrap();
    assert_eq!(event["type"], "interrupt");
    assert_eq!(event["text"], "later!\nnow");
    assert!(app.draft.text.is_empty());
}

#[test]
fn slash_completion_is_stable_and_config_is_local() {
    let (mut app, rx) = start();
    app.paste("/con");
    assert_eq!(app.suggestions[0].0, "/config");
    key(&mut app, K::Down);
    assert_eq!(app.draft.text, "/con");
    key(&mut app, K::Tab);
    assert_eq!(app.draft.text, "/context ");
    ctrl(&mut app, 'c');
    app.paste("/config");
    assert!(!app.suggestions.is_empty());
    key(&mut app, K::Backspace);
    key(&mut app, K::Enter);
    assert!(app.panel.is_some());
    assert!(rx.try_recv().is_err());
    for c in "/time".chars() {
        key(&mut app, K::Char(c));
    }
    let rows = screen(&mut app, 28, 5).join("\n");
    assert!(rows.contains("│ / time▏") && rows.contains("Time format"));
    key(&mut app, K::Right);
    let rows = screen(&mut app, 70, 20).join("\n");
    assert!(rows.contains("12-hour (") && rows.contains("24-hour ("));
    key(&mut app, K::Left);
    assert!(screen(&mut app, 40, 18).join("\n").contains("/ time▏"));
    key(&mut app, K::Enter);
    screen(&mut app, 60, 18);
    key(&mut app, K::Down);
    key(&mut app, K::Enter);
    assert_eq!(
        rx.recv().unwrap(),
        json!({"type":"submit","text":"/time-format 24h"})
    );
}

#[test]
fn loading_tabs_allow_navigation_and_refresh_only_on_demand() {
    let (mut app, rx) = start();
    enter(&mut app, "/usage");
    assert_eq!(rx.recv().unwrap()["text"], "/usage");
    assert!(screen(&mut app, 40, 18).join("\n").contains("Loading"));
    key(&mut app, K::Left);
    app.receive(json!({"type":"status","usage":{"tier":"T1","week":{"used":8,"limit":10},"five_hours":{"used":1,"limit":null}}}));
    assert!(
        screen(&mut app, 80, 22)
            .join("\n")
            .contains("Search settings")
    );
    key(&mut app, K::Right);
    let rows = screen(&mut app, 80, 24).join("\n");
    assert!(rows.contains("80% used") && rows.contains("Unlimited"));
    screen(&mut app, 28, 5);
    assert!(rx.try_recv().is_err());
    key(&mut app, K::Char('R'));
    assert_eq!(rx.recv().unwrap()["text"], "/usage");
}

#[test]
fn approval_default_is_deny_and_shortcuts_cannot_consent_alone() {
    let (mut app, rx) = start();
    let event = json!({"type":"approval","text":"Allow operation?","id":9,"choices":["once","session","deny"]});
    app.receive(event.clone());
    screen(&mut app, 80, 20);
    assert!(app.fresh);
    key(&mut app, K::Enter);
    assert_eq!(
        rx.recv().unwrap(),
        json!({"type":"approval","id":9,"choice":"deny"})
    );
    app.receive(event.clone());
    screen(&mut app, 80, 20);
    app.paste("y\r");
    key(&mut app, K::Char('y'));
    for mods in [M::SHIFT, M::CONTROL, M::ALT] {
        modified(&mut app, K::Enter, mods);
    }
    assert!(rx.try_recv().is_err());
    key(&mut app, K::Enter);
    assert_eq!(rx.recv().unwrap()["choice"], "once");
    app.receive(event);
    key(&mut app, K::Esc);
    assert_eq!(rx.recv().unwrap()["choice"], "deny");
}

#[test]
fn every_approval_page_must_be_visible_and_size_change_resets_review() {
    let (mut app, rx) = start();
    app.receive(json!({"type":"approval","text":format!("Allow?\n{}last line","do work\n".repeat(10)),"id":"req","choices":["y","a","n"]}));
    screen(&mut app, 28, 5);
    key(&mut app, K::Char('y'));
    for _ in 0..4 {
        key(&mut app, K::Enter);
        assert!(rx.try_recv().is_err());
        key(&mut app, K::PageDown);
        screen(&mut app, 28, 5);
    }
    screen(&mut app, 40, 12);
    key(&mut app, K::Enter);
    assert!(rx.try_recv().is_err());
    for _ in 0..20 {
        key(&mut app, K::PageDown);
        screen(&mut app, 40, 12);
    }
    assert!(screen(&mut app, 40, 12).join("\n").contains("last line"));
    key(&mut app, K::Enter);
    assert_eq!(rx.try_recv().unwrap()["choice"], "y");
}

#[test]
fn clock_and_rate_rounding_change_only_footer() {
    assert_eq!(
        retime("Done in 0.35s · 42.5 TPS · 12:00 AM", "24h"),
        "Done in 0.35s · 42.5 TPS · 00:00"
    );
    assert_eq!(retime("Done in 1s · 14:37", "12h"), "Done in 1s · 2:37 PM");
    assert_eq!(retime("Done in 1s · 25:00", "12h"), "Done in 1s · 25:00");
    let stats = timing(
        &json!({"elapsed":59.999,"tps":48.52,"clock":"12:15","blocked":1}),
        Duration::ZERO,
        None,
    );
    assert_eq!(stats, "1 action blocked · 1m 0s · 48.5 TPS · 12:15");
}

#[test]
fn sticky_question_survives_reflow_append_and_commit() {
    let mut history = History::default();
    history.push(Role::Question, "Which line?");
    let answer = (1..=300)
        .map(|n| format!("Line {n} in a long reply\n"))
        .collect::<String>();
    history.delta(&answer);
    history.scroll(-30);
    let page = history.page(40, 7, "24h");
    assert!(history.reading());
    assert!(page.rows[0].question);
    let first = page.rows[1].text();
    history.delta("more");
    assert_eq!(history.page(40, 7, "24h").rows[1].text(), first);
    history.commit(&answer, "Done in 1s · 01:23".into());
    assert_eq!(history.page(70, 20, "24h").rows[1].text(), first);
    history.follow();
    assert!(
        history
            .page(40, 7, "12h")
            .rows
            .last()
            .unwrap()
            .text()
            .contains("1:23 AM")
    );
    assert_eq!(
        history
            .permanent(70, "24h")
            .filter(|row| row.text().contains("Which line?"))
            .count(),
        1
    );
}

#[test]
fn tool_details_are_masked_limited_and_not_links() {
    let mut history = History::default();
    for n in 0..65 {
        history.tool(&format!("Read {n}"), "https://example.org/file");
    }
    let detail = format!("{}{}{}", "ghp_", "x".repeat(8200), " tail");
    history.tool("Result", &detail);
    assert_eq!(history.steps.len(), 64);
    assert!(history.steps[0].0.ends_with("2"));
    assert!(history.steps.back().unwrap().1.contains("[redacted]"));
    history.tool("Result", &format!("{}END", "界".repeat(8192)));
    let body = &history.steps.back().unwrap().1;
    assert!(body.ends_with("END") && body.chars().count() <= 8192);
    history.toggle(None);
    assert!(
        history
            .permanent(80, "12h")
            .all(|r| r.spans.iter().all(|s| s.link.is_none()))
    );
}

#[test]
fn mouse_reverse_drag_highlights_wide_characters_without_opening_links() {
    let (mut app, _rx) = start();
    app.paste("abcdef界");
    let frame = app.frame(40, 18);
    let y = frame.cursor.unwrap().0 as u16;
    for (kind, x) in [
        (Mouse::Down(MouseButton::Left), 9),
        (Mouse::Drag(MouseButton::Left), 4),
    ] {
        app.mouse(
            MouseEvent {
                kind,
                column: x,
                row: y,
                modifiers: M::NONE,
            },
            &frame,
        );
    }
    assert_eq!(&app.draft.text[app.draft.range()], "cdef界");
    let rows = app.frame(28, 5).rows;
    assert!(
        rows.iter()
            .flat_map(|r| &r.spans)
            .any(|s| s.ink == Ink::Selected && s.text == "cdef界")
    );
    app.paste("Z");
    assert_eq!(app.draft.text, "abZ");
}

#[test]
fn all_panels_fit_tiny_and_large_grids() {
    for panel in [0, 1, 2, 3, 4] {
        let (mut app, _rx) = start();
        match panel {
            0 => app.paste("abc 👨‍👩‍👧‍👦\nשלום\nabc"),
            1 => enter(&mut app, "/config"),
            2 => app.receive(
                json!({"type":"approval","text":"Allow?\n+界\n-test","id":5,"choices":["y","n"]}),
            ),
            3 => app.paste("/"),
            _ => {
                enter(&mut app, "hello");
                app.receive(json!({"type":"delta","text":"**hello**\nworld"}));
                app.paste("work");
            }
        }
        for w in [1, 2, 3, 4, 7, 14, 18, 20, 28, 40, 79, 80, 160, 172] {
            for h in [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 16, 24, 60] {
                screen(&mut app, w, h);
            }
        }
    }
}

#[test]
fn plain_stream_replaces_deltas_and_denies_redirected_approval() {
    let (tx, output) = channel();
    let (input, rx) = channel();
    for event in [
        json!({"type":"delta","text":"unfinished"}),
        json!({"type":"approval","id":"req","text":"Approve?","choices":["y","n"]}),
        json!({"type":"answer","text":"\u{1b}[31mfinal"}),
    ] {
        input.send(event).unwrap();
    }
    let mut out = vec![];
    plain::run(
        json!({}),
        tx,
        rx,
        &b"question\n/exit\n"[..],
        &mut out,
        false,
    )
    .unwrap();
    let text = String::from_utf8(out).unwrap();
    assert!(!text.contains('\x1b') && !text.contains("unfinished"));
    assert_eq!(text.matches("final").count(), 1);
    assert_eq!(output.recv().unwrap()["text"], "question");
    assert_eq!(output.recv().unwrap()["choice"], "n");
    assert_eq!(output.recv().unwrap()["type"], "exit");
}

#[test]
fn anchored_terminal_marks_prompt_keeps_cursor_at_top_and_commits_once() {
    let (mut app, _rx) = start();
    let screen = Screen {
        enhanced: true,
        color: true,
        truecolor: true,
        anchor: true,
        kitty: true,
    };
    let mut out = vec![];
    app.history.push(Role::Question, "first question");
    app.history.delta("early");
    let frame = app.frame(80, 12);
    screen.paint(&mut out, None, &frame).unwrap();
    let rendered = String::from_utf8(out).unwrap();
    assert!(rendered.contains("\x1b]133;A"));
    assert!(rendered.ends_with("\x1b[1;1H\x1b[?2026l"));
    assert!(!rendered.contains("?1049"));
    app.history.commit("final answer", String::new());
    let mut out = vec![];
    screen.finish(&mut out, &mut app, 40, 18).unwrap();
    let committed = String::from_utf8(out).unwrap();
    assert_eq!(committed.matches("first question").count(), 1);
    assert_eq!(committed.matches("final answer").count(), 1);
    assert!(!committed.contains("early") && !committed.contains("133;"));
}

#[test]
fn unrelated_shortcuts_cannot_cancel_or_submit_busy_work() {
    let (mut app, rx) = start();
    enter(&mut app, "start");
    rx.recv().unwrap();
    app.paste("held");
    modified(&mut app, K::Esc, M::CONTROL);
    modified(&mut app, K::Enter, M::CONTROL | M::ALT);
    modified(&mut app, K::Char('a'), M::ALT);
    assert!(rx.try_recv().is_err());
    assert_eq!(app.draft.text, "held");
}

#[test]
fn explicit_queue_never_jumps_ahead_of_other_messages() {
    let (mut app, rx) = start();
    enter(&mut app, "start");
    rx.recv().unwrap();
    app.receive(json!({"type":"delta","text":"started"}));
    app.paste("later");
    ctrl(&mut app, 'q');
    assert_eq!(rx.recv().unwrap(), json!({"type":"queue","text":"later"}));
    app.paste("sooner");
    ctrl(&mut app, 's');
    assert_eq!(
        rx.recv().unwrap(),
        json!({"type":"queue","text":"sooner","front":true})
    );
    app.paste("now");
    modified(&mut app, K::Enter, M::CONTROL);
    assert_eq!(rx.recv().unwrap()["text"], "sooner\nlater\nnow");
}

#[test]
fn overlapping_approval_is_declined_without_retiring_first_prompt() {
    let (mut app, rx) = start();
    for id in [1, 2] {
        app.receive(json!({"type":"approval","text":"Review","choices":["allow","deny"],"id":id}));
    }
    assert_eq!(
        rx.try_recv().unwrap(),
        json!({"type":"approval","id":2,"choice":"deny"})
    );
    assert!(app.approval());
    key(&mut app, K::Esc);
    assert_eq!(rx.try_recv().unwrap()["id"], 1);
}

#[test]
fn read_only_never_cycles_but_ask_wraps_in_five_changes() {
    let (mut app, rx) = start();
    for mode in ["auto_edit", "plan", "yolo", "yolofr", "ask"] {
        key(&mut app, K::BackTab);
        assert_eq!(rx.recv().unwrap(), json!({"type":"mode","mode":mode}));
    }
    app.receive(json!({"type":"status","mode":"read_only"}));
    key(&mut app, K::BackTab);
    assert!(rx.try_recv().is_err());
    assert!(
        screen(&mut app, 80, 12)
            .last()
            .unwrap()
            .contains("Read-only")
    );
}

#[test]
fn changing_modes_or_receiving_an_id_preserves_history() {
    let (tx, _rx) = channel();
    let mut app = App::new(json!({}), tx);
    enter(&mut app, "hello");
    app.receive(json!({"type":"status","session_id":"first"}));
    assert!(app.busy.is_some());
    app.receive(json!({"type":"answer","text":"reply"}));
    let rows = screen(&mut app, 80, 22).join("\n");
    assert!(rows.contains("hello") && rows.contains("reply"));
    app.receive(json!({"type":"status","session_id":"new","history":[]}));
    assert!(!screen(&mut app, 80, 22).join("\n").contains("hello"));
}

#[test]
fn display_preserves_literal_asterisks_in_code() {
    assert_eq!(
        markdown(r"`file\*` **2*3 + 4*5**").text(),
        r"file\* 2*3 + 4*5"
    );
}

#[test]
fn interaction_reveals_no_tool_details_until_requested() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"tool","text":"Read 2 files","detail":"first\nsecond"}));
    let frame = app.frame(80, 20);
    let y = frame
        .rows
        .iter()
        .position(|r| r.text().contains("Read 2 files"))
        .unwrap();
    assert!(!frame.rows.iter().any(|r| r.text().contains("second")));
    for kind in [Mouse::Down(MouseButton::Left), Mouse::Up(MouseButton::Left)] {
        app.mouse(
            MouseEvent {
                kind,
                column: 5,
                row: y as u16,
                modifiers: M::NONE,
            },
            &frame,
        );
    }
    assert!(screen(&mut app, 80, 20).join("\n").contains("second"));
    app.receive(json!({"type":"answer","text":"done"}));
    enter(&mut app, "/steps");
    screen(&mut app, 80, 20);
    key(&mut app, K::Enter);
    assert!(screen(&mut app, 80, 24).join("\n").contains("2 │ second"));
}

#[test]
fn metrics_fit_and_only_values_use_threshold_colours() {
    let data = json!({"context_pct":56,"mode":"ask","resources":{"ram":{"used_gb":1.6,"total_gb":2,"percent":80},"gpu":100,"cpu":27},"ci":"passing"});
    let row = status::footer(&data, 140, false, None);
    assert!(
        row.spans
            .iter()
            .any(|span| span.ink == Ink::Warn && span.text == "1.6/2 GB (80%)")
    );
    assert!(
        row.spans
            .iter()
            .any(|span| span.ink == Ink::Error && span.text == "100%")
    );
    let report = status::panel(&data, 0, 100)
        .iter()
        .map(Row::text)
        .collect::<Vec<_>>()
        .join("\n");
    assert!(report.contains("1.6/2 GB (80%)"));
    for w in 1..180 {
        assert!(status::footer(&data, w, false, None).width <= w);
    }
}

#[test]
fn plain_config_supports_numbered_selections_and_has_no_escapes() {
    let (tx, output) = channel();
    let (input, rx) = channel();
    input
        .send(json!({"type":"status","time_format":"24h"}))
        .unwrap();
    let mut out = vec![];
    plain::run(
        json!({"model":"sample\u{1b}[3J"}),
        tx,
        rx,
        &b"/config\n4\n2\n/exit\n"[..],
        &mut out,
        false,
    )
    .unwrap();
    assert_eq!(
        output.try_recv().unwrap(),
        json!({"type":"submit","text":"/time-format 24h"})
    );
    assert!(!out.contains(&27));
}

#[test]
fn terminal_exit_preserves_one_logical_question_for_native_reflow() {
    let (mut app, _rx) = start();
    let question = "Long question with several words and punctuation.";
    app.history.push(Role::Question, question);
    let screen = Screen {
        enhanced: false,
        color: false,
        truecolor: false,
        anchor: false,
        kitty: false,
    };
    let mut out = Vec::new();
    screen.finish(&mut out, &mut app, 18, 10).unwrap();
    assert_eq!(String::from_utf8(out).unwrap().matches(question).count(), 1);
}

#[test]
fn path_listing_respects_ignore_rules_and_skips_non_project_data() {
    let dir = std::env::temp_dir().join(format!("jarvis-terminal-files-{}", std::process::id()));
    std::fs::create_dir(&dir).unwrap();
    for name in [
        "AGENTS.md",
        "other.instructions.md",
        "keep.rs",
        "skip.log",
        "test.md",
    ] {
        std::fs::write(dir.join(name), "").unwrap();
    }
    std::fs::write(dir.join(".gitignore"), "*.log\n").unwrap();
    #[cfg(unix)]
    std::os::unix::fs::symlink(dir.join("test.md"), dir.join("link.md")).unwrap();
    let paths = platform::files(&dir);
    assert_eq!(paths, [".gitignore", "keep.rs", "test.md"]);
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn shift_and_control_shortcuts_cannot_change_read_only_permission() {
    let (tx, rx) = channel();
    let mut app = App::new(json!({"mode":"read-only"}), tx);
    key(&mut app, K::BackTab);
    assert!(rx.try_recv().is_err());
    assert!(screen(&mut app, 50, 15).join("\n").contains("Read-only"));
}

#[test]
fn selecting_a_prompt_in_an_approval_cannot_submit_hidden_text() {
    let mut p = menu::Picker::request(
        &json!({"type":"approval","id":"demo","text":"action","choices":["once","deny"]}),
    );
    p.draw(20, 1);
    p.key(KeyEvent::new(K::Char('y'), M::NONE));
    assert_eq!(p.key(KeyEvent::new(K::Enter, M::NONE)), menu::Action::Stay);
}

#[test]
fn native_history_contains_one_canonical_answer_and_coloured_diff() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"tool","text":"Changes","detail":"@@ header\n-old\n+new"}));
    app.receive(json!({"type":"delta","text":"incomplete"}));
    app.receive(json!({"type":"answer","text":"complete answer","timing":"Done in 3s · 15:05"}));
    ctrl(&mut app, 'o');
    let mut output = vec![];
    for row in app.history.permanent(80, "12h") {
        draw(&mut output, row, true, false, false).unwrap();
    }
    let text = String::from_utf8(output).unwrap();
    assert!(text.contains("\x1b[32m+new"));
    assert!(text.contains("3:05 PM") && !text.contains("incomplete"));
    assert_eq!(text.matches("complete answer").count(), 1);
}

#[test]
fn closing_status_cannot_steal_a_later_slash_notice() {
    let (mut app, _rx) = start();
    enter(&mut app, "/status");
    app.receive(json!({"type":"status","mode":"ask","context_pct":8}));
    key(&mut app, K::Esc);
    enter(&mut app, "/trust");
    app.receive(json!({"type":"notice","text":"Trusted folders here"}));
    assert!(
        screen(&mut app, 80, 22)
            .join("\n")
            .contains("Trusted folders here")
    );
}

#[test]
fn unmodified_paste_never_opens_file_completion_in_untrusted_project() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"status","trusted":false}));
    app.tasks.files.push("sample.txt".into());
    app.paste("edit @sample");
    assert!(app.suggestions.is_empty());
}

#[test]
fn disabled_voice_does_not_send_a_toggle_and_configured_key_works() {
    let (mut app, rx) = start();
    app.receive(json!({"type":"status","ptt_key":"c-r"}));
    ctrl(&mut app, 'g');
    assert!(rx.try_recv().is_err());
    ctrl(&mut app, 'r');
    assert_eq!(rx.try_recv().unwrap()["type"], "ptt");
    app.receive(json!({"type":"status","no_voice":true}));
    ctrl(&mut app, 'r');
    assert!(rx.try_recv().is_err());
}

#[test]
fn disabled_readings_disappear_from_status() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"status","resources":{"ram":79}}));
    assert!(screen(&mut app, 80, 12).last().unwrap().contains("RAM"));
    app.receive(json!({"type":"status","monitor_resources":false}));
    assert!(!screen(&mut app, 80, 12).last().unwrap().contains("RAM"));
}

#[test]
fn plain_commands_print_structured_account_and_session_reports() {
    let (tx, _output) = channel();
    let (input, rx) = channel();
    input
        .send(json!({"type":"status","usage":{"tier":"T1","five_hours":{"used":50,"limit":100}}}))
        .unwrap();
    input
        .send(json!({"type":"status","session_id":"session-01"}))
        .unwrap();
    let mut out = vec![];
    plain::run(
        json!({}),
        tx,
        rx,
        &b"/usage\n/status\n/exit\n"[..],
        &mut out,
        false,
    )
    .unwrap();
    let text = String::from_utf8(out).unwrap();
    assert!(
        text.contains("Token usage (T1)")
            && text.contains("50% used")
            && text.contains("session-01")
    );
}

#[test]
fn settings_keys_are_distinguishable_without_colour() {
    let mut config = menu::Config::new(1);
    let focused = config.draw(&json!({}), 60, 9);
    config.key(KeyEvent::new(K::Down, M::NONE), &json!({}));
    let items = config.draw(&json!({}), 60, 9);
    assert_ne!(focused[0].text(), items[0].text());
    assert!(
        items
            .iter()
            .any(|row| row.text().contains("❯ Thinking effort"))
    );
}

#[test]
fn development_banner_preserves_home_abbreviation_and_no_build_prefix() {
    let (tx, _rx) = channel();
    let home = std::env::home_dir().unwrap();
    let mut app = App::new(
        json!({"build":"dev","date":"development","version":"0.1.0","folder":home.join("sample-project")}),
        tx,
    );
    let rows = screen(&mut app, 100, 20);
    assert!(rows[0].contains("Version: development"));
    assert!(rows[2].contains("~/sample-project") || rows[2].contains("~\\sample-project"));
}

#[test]
fn desktop_turn_spacing_and_settings_match_the_inline_client() {
    let (mut app, _rx) = start();
    enter(&mut app, "fixture question");
    app.receive(json!({"type":"answer","text":"fixture reply"}));
    let rows = screen(&mut app, 115, 32);
    let q = rows
        .iter()
        .position(|s| s.contains("fixture question"))
        .unwrap();
    let a = rows
        .iter()
        .position(|s| s.contains("fixture reply"))
        .unwrap();
    assert_eq!(q, 5);
    assert_eq!(a, q + 2);
    enter(&mut app, "/config");
    let rows = screen(&mut app, 115, 32);
    let f = rows.iter().find(|s| s.contains("Thinking effort")).unwrap();
    assert!(f.contains("high") && f.find("high").unwrap() < 45);
}
