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

pub(super) fn start() -> (App, Receiver<Value>) {
    let (tx, rx) = channel();
    (
        App::new(
            json!({"version":"0.1","build":1446,"date":"14/12/2026","folder":"demo","model":"jarvis","title":"Notes","session_id":"fixture","mode":"ask"}),
            tx,
        ),
        rx,
    )
}

pub(super) fn key(app: &mut App, code: K) {
    modified(app, code, M::NONE);
}
pub(super) fn modified(app: &mut App, code: K, mods: M) {
    app.key(KeyEvent::new(code, mods), 80, 10);
}
pub(super) fn ctrl(app: &mut App, c: char) {
    modified(app, K::Char(c), M::CONTROL);
}
pub(super) fn enter(app: &mut App, text: &str) {
    app.paste(text);
    key(app, K::Enter);
}
pub(super) fn screen(app: &mut App, w: usize, h: usize) -> Vec<String> {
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
    // A link named after its own site hides nothing, so the name is enough.
    let body = markdown("Born in 1990 ([example.org](https://www.example.org/wiki/Someone)).");
    assert_eq!(body.text(), "Born in 1990 (example.org).");
    assert_eq!(
        body.link(16).as_deref(),
        Some("https://www.example.org/wiki/Someone")
    );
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
    assert!(text.contains("Results\n- alpha\n- beta"));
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
    for body in ["!sudo -S example".to_owned(), "sudo -S example".into()] {
        app.paste(&body);
        ctrl(&mut app, 'q');
        ctrl(&mut app, 's');
        key(&mut app, K::Enter);
        assert!(rx.try_recv().is_err());
        assert_eq!(app.draft.expand(), body);
        app.draft = Draft::default();
    }
    // Disruptive slash commands queue for end-of-turn on Enter or Ctrl+Q, never steer on Ctrl+S.
    app.paste("/clear");
    assert_eq!(app.follow_label(), "ENTER queue after turn");
    ctrl(&mut app, 's');
    assert!(rx.try_recv().is_err());
    key(&mut app, K::Enter);
    assert_eq!(
        rx.recv().unwrap(),
        json!({"type":"queue","text":"/clear","id":"ui-1","kind":"command","session_id":"fixture"})
    );
    assert!(app.draft.text.is_empty());
    // It waits right above the input, apart from the progress line, dressed as a message.
    let page = screen(&mut app, 80, 30);
    let at = page
        .iter()
        .position(|row| row.contains("❯ /clear"))
        .unwrap();
    assert!(page[at].contains("after this reply"));
    assert_eq!(page[at - 1].trim(), "");
    assert!(page[at + 1].contains("Press up to edit queued messages"));
    assert_eq!(page[at + 2].trim(), "");
    assert!(
        page[..at]
            .iter()
            .any(|row| row.contains("Working") || row.contains("Thinking"))
    );
    // Up takes it out of the queue and never submits it.
    key(&mut app, K::Up);
    assert_eq!(app.draft.expand(), "/clear");
    ctrl(&mut app, 'u');
    assert_eq!(
        rx.try_recv().unwrap(),
        json!({"type":"recall","id":"ui-1","session_id":"fixture"})
    );
    // Safe slash commands run immediately while busy without steering the model.
    app.paste("/context");
    assert_eq!(app.follow_label(), "ENTER run command now");
    ctrl(&mut app, 's');
    assert!(rx.try_recv().is_err());
    key(&mut app, K::Enter);
    assert_eq!(
        rx.recv().unwrap(),
        json!({"type":"busy_slash","text":"/context"})
    );
    // Pure-UI commands like /help and /config run directly while busy.
    enter(&mut app, "/help");
    assert!(rx.try_recv().is_err());
    assert!(app.busy.is_some());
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
    assert_eq!(
        rx.recv().unwrap(),
        json!({"type":"steer","id":"ui-1","session_id":"fixture","kind":"message","text":"adjust"})
    );
    app.receive(json!({"type":"accepted","text":"adjust"}));
    app.paste("later");
    ctrl(&mut app, 'q');
    assert_eq!(rx.recv().unwrap()["type"], "queue");
    key(&mut app, K::Up);
    assert_eq!(rx.try_recv().unwrap()["type"], "recall");
    assert_eq!(app.draft.text, "later");
    app.draft.move_to(5, false);
    app.paste("!");
    ctrl(&mut app, 'q');
    let edit = rx.try_recv().unwrap();
    assert_eq!(edit["type"], "queue");
    assert_eq!(edit["text"], "later!");
    app.paste("now");
    ctrl(&mut app, 'x');
    ctrl(&mut app, 's');
    let event = rx.recv().unwrap();
    assert_eq!(event["type"], "queue");
    assert_eq!(event["text"], "now");
    assert_eq!(rx.try_recv().unwrap()["id"], event["id"]);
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
        json!({"type":"setting","text":"set:time_format 24h"})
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
    assert_eq!(stats, "1 action blocked · 1m 0s · 49 TPS · 12:15");
}

#[test]
fn sticky_question_survives_reflow_append_and_commit() {
    let mut history = History::default();
    history.push(Role::Question, "Which line?");
    let answer = (1..=300)
        .map(|n| format!("Line {n} in a long reply  \n"))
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
            .iter()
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
    history.tool("Result", &format!("{}END", "界".repeat(8192)));
    history.toggle(None);
    let rows = history.permanent(80, "12h");
    let body = rows.iter().map(Row::text).collect::<Vec<_>>().join("\n");
    assert!(body.contains("[redacted]") && !body.contains("ghp_"));
    assert!(body.trim_end().ends_with("END") && body.matches('界').count() < 8192);
    assert!(
        rows.iter()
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
                app.receive(json!({"type":"delta","accepted":true,"text":"**hello**\nworld"}));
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
        palette: Palette::TrueColor,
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
    screen.leave(&mut out, 18).unwrap();
    screen.transcript(&mut out, &mut app, 40).unwrap();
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
    app.receive(json!({"type":"delta","accepted":true,"text":"started"}));
    app.paste("later");
    ctrl(&mut app, 'q');
    assert_eq!(
        rx.recv().unwrap(),
        json!({"type":"queue","id":"ui-1","session_id":"fixture","kind":"message","text":"later"})
    );
    app.paste("sooner");
    ctrl(&mut app, 's');
    assert_eq!(
        rx.recv().unwrap(),
        json!({"type":"queue","id":"ui-2","session_id":"fixture","kind":"message","text":"sooner","front":true})
    );
    app.paste("now");
    modified(&mut app, K::Enter, M::CONTROL);
    let draft = rx.try_recv().unwrap();
    assert_eq!(draft["text"], "now");
    assert_eq!(
        rx.try_recv().unwrap(),
        json!({"type":"send_now","id":draft["id"],"session_id":"fixture"})
    );
    let rows = screen(&mut app, 80, 22).join("\n");
    assert!(rows.find("sooner").unwrap() < rows.find("later").unwrap());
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
        json!({"type":"setting","text":"set:time_format 24h"})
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
        palette: Palette::Indexed,
        anchor: false,
        kitty: false,
    };
    let mut out = Vec::new();
    screen.leave(&mut out, 10).unwrap();
    screen.transcript(&mut out, &mut app, 18).unwrap();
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
        draw(&mut output, &row, true, Palette::Indexed, false).unwrap();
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
    enter(&mut app, "/context");
    app.receive(json!({"type":"notice","text":"Context report here"}));
    assert!(
        screen(&mut app, 80, 22)
            .join("\n")
            .contains("Context report here")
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

pub(super) fn with_recall(entries: Value) -> (App, Receiver<Value>) {
    let (tx, rx) = channel();
    (
        App::new(
            json!({"input_history":entries,"history":[{"role":"user","content":"transcript only"}]}),
            tx,
        ),
        rx,
    )
}

#[test]
fn persisted_recall_is_independent_of_conversation_and_restores_the_draft() {
    let (mut app, rx) = with_recall(json!([
        "older",
        "/help",
        "sudo -S test",
        "[Image #1]",
        "[Pasted text #5 +8 lines]",
        "x".repeat(501),
        "bad\u{1b}[2J"
    ]));
    app.paste("my draft");
    key(&mut app, K::Left);
    key(&mut app, K::Up);
    assert_eq!(app.draft.text, "/help");
    key(&mut app, K::Up);
    assert_eq!(app.draft.text, "older");
    key(&mut app, K::Down);
    key(&mut app, K::Down);
    assert_eq!(app.draft.text, "my draft");
    assert_eq!(app.draft.cursor, 7);
    assert!(rx.try_recv().is_err());
    let (mut app, _rx) = with_recall(json!([]));
    key(&mut app, K::Up);
    assert!(app.draft.text.is_empty());
}

#[test]
fn persist_only_accepted_input_and_never_bodies_or_generated_commands() {
    let (mut app, rx) = with_recall(json!([]));
    app.paste("draft");
    ctrl(&mut app, 'c');
    assert!(rx.try_recv().is_err());
    enter(&mut app, "start");
    assert_eq!(
        rx.try_recv().unwrap(),
        json!({"type":"submit","text":"start"})
    );
    assert_eq!(
        rx.try_recv().unwrap(),
        json!({"type":"input_history","text":"start"})
    );
    enter(&mut app, "wait");
    assert_eq!(rx.try_recv().unwrap()["type"], "steer");
    assert!(rx.try_recv().is_err());
    key(&mut app, K::Up);
    assert_eq!(rx.try_recv().unwrap()["type"], "recall");
    ctrl(&mut app, 'u');
    assert!(app.draft.text.is_empty() && rx.try_recv().is_err());
    app.receive(json!({"type":"pending","items":[]}));
    enter(&mut app, "accepted");
    assert_eq!(rx.try_recv().unwrap()["type"], "steer");
    app.receive(json!({"type":"accepted","text":"accepted"}));
    assert_eq!(
        rx.try_recv().unwrap(),
        json!({"type":"input_history","text":"accepted"})
    );
    app.receive(json!({"type":"accepted","text":"accepted"}));
    assert!(rx.try_recv().is_err());
    app.receive(json!({"type":"answer","text":"done"}));
    key(&mut app, K::Up);
    assert_eq!(app.draft.text, "accepted");
    ctrl(&mut app, 'c');
    for line in [
        "sudo -S test".to_owned(),
        "x".repeat(501),
        "a\n".repeat(6),
        "[Video #1]".to_owned(),
        "[Pasted text #2 +10 lines]".to_owned(),
    ] {
        enter(&mut app, &line);
        assert_eq!(rx.try_recv().unwrap()["type"], "submit");
        app.receive(json!({"type":"answer","text":"ok"}));
        assert!(rx.try_recv().is_err());
    }
    app.act(menu::Action::Submit("/effort high".into()));
    assert_eq!(rx.try_recv().unwrap()["type"], "submit");
    assert!(rx.try_recv().is_err());
}

#[test]
fn queued_paste_remains_compact_across_answer_and_acceptance() {
    let (mut app, rx) = with_recall(json!([]));
    enter(&mut app, "hello");
    rx.try_iter().for_each(drop);
    let body = "sample".repeat(90);
    app.paste(&body);
    let marker = app.draft.text.clone();
    ctrl(&mut app, 'q');
    assert_eq!(rx.try_recv().unwrap()["text"], body);
    app.receive(json!({"type":"answer","text":"done"}));
    app.receive(json!({"type":"accepted","text":body}));
    assert!(rx.try_recv().is_err());
    key(&mut app, K::Up);
    assert_eq!(app.draft.text, marker);
    assert_eq!(app.draft.expand(), body);
    assert!(!screen(&mut app, 80, 40).join("").contains("samplesample"));
}

#[test]
fn send_now_is_one_history_entry_only_after_acceptance() {
    let (mut app, rx) = with_recall(json!([]));
    enter(&mut app, "start");
    rx.try_iter().for_each(drop);
    enter(&mut app, "a");
    app.paste("b");
    modified(&mut app, K::Enter, M::CONTROL);
    assert_eq!(rx.try_recv().unwrap()["type"], "steer");
    let now = rx.try_recv().unwrap();
    assert_eq!(now["type"], "queue");
    assert_eq!(now["text"], "b");
    assert_eq!(rx.try_recv().unwrap()["id"], now["id"]);
    assert!(rx.try_recv().is_err());
    app.receive(json!({"type":"answer","cancelled":true}));
    app.receive(json!({"type":"accepted","text":"b"}));
    assert_eq!(
        rx.try_recv().unwrap(),
        json!({"type":"input_history","text":"b"})
    );
    assert!(rx.try_recv().is_err());
}

#[test]
fn bare_rename_prompts_inline_and_can_be_cancelled_without_submitting() {
    let (mut app, rx) = start();
    enter(&mut app, "/rename");
    assert!(rx.try_recv().is_err());
    assert!(app.frame(40, 12).cursor.is_some());
    app.paste("/exit");
    assert!(app.suggestions.is_empty());
    key(&mut app, K::Esc);
    assert!(app.draft.text.is_empty() && rx.try_recv().is_err());
    enter(&mut app, "/rename");
    enter(&mut app, " # New    name\n/exit");
    assert_eq!(
        rx.try_recv().unwrap(),
        json!({"type":"submit","text":"/rename New name"})
    );
    assert!(rx.try_recv().is_err());
    enter(&mut app, "/rename");
    key(&mut app, K::Enter);
    assert!(rx.try_recv().is_err());
    enter(&mut app, "/rename Notes");
    assert_eq!(rx.try_recv().unwrap()["text"], "/rename Notes");
}

#[test]
fn plain_rename_prompts_and_normalizes_the_session_name() {
    let (tx, output) = channel();
    let (input, rx) = channel();
    input
        .send(json!({"type":"status","title":"New name"}))
        .unwrap();
    drop(input);
    let mut out = vec![];
    plain::run(
        json!({}),
        tx,
        rx,
        &b"/rename\n # New  name \n/exit\n"[..],
        &mut out,
        true,
    )
    .unwrap();
    assert_eq!(output.try_recv().unwrap()["text"], "/rename New name");
    assert_eq!(output.try_recv().unwrap()["type"], "exit");
}

#[test]
fn function_key_dictation_uses_exact_modifiers_including_help_and_recording_hint() {
    let (mut app, rx) = start();
    for (name, mods, code, label) in [
        ("F4", M::NONE, K::F(4), "F4"),
        ("c-f12", M::CONTROL, K::F(12), "CTRL+F12"),
        ("s-f5", M::SHIFT, K::F(5), "SHIFT+F5"),
        ("c-space", M::CONTROL, K::Char(' '), "CTRL+SPACE"),
    ] {
        app.receive(json!({"type":"status","ptt_key":name,"ptt_recording":true}));
        ctrl(&mut app, 'g');
        modified(&mut app, code, mods | M::ALT);
        assert!(rx.try_recv().is_err());
        modified(&mut app, code, mods);
        assert_eq!(rx.try_recv().unwrap(), json!({"type":"ptt"}));
        assert!(app::help(&app.data).contains(label));
        assert!(screen(&mut app, 80, 12).last().unwrap().contains(label));
    }
}

#[test]
fn exact_width_newline_does_not_leave_a_phantom_editor_row() {
    let mut d = Draft::default();
    d.insert("界ab\nnext");
    let e = d.layout(6);
    assert_eq!(e.cursor, (2, 2));
    assert_eq!(e.rows[1].text(), "  next");
}

#[test]
fn approval_and_settings_have_a_visible_choice_even_on_two_rows() {
    let (mut app, _rx) = start();
    enter(&mut app, "/config");
    let rows = screen(&mut app, 32, 2);
    assert!(!rows[0].starts_with('❯'));
    key(&mut app, K::Esc);
    app.receive(json!({"type":"approval","text":"fixture","choices":["once","deny"],"id":7}));
    assert!(screen(&mut app, 32, 2).join("").contains("[N]"));
}

#[test]
fn monochrome_selection_remains_visible_without_color_sequences() {
    let mut buf = vec![];
    draw(
        &mut buf,
        &Row::new("selection", Ink::Selected),
        false,
        Palette::Indexed,
        true,
    )
    .unwrap();
    assert_eq!(buf, b"\x1b[7mselection\x1b[27m");
}

#[test]
fn resizing_invalidates_unchanged_rows_and_erases_only_the_live_grid() {
    let (mut app, _rx) = start();
    let screen = Screen {
        enhanced: false,
        color: false,
        palette: Palette::Indexed,
        anchor: false,
        kitty: false,
    };
    let large = app.frame(80, 24);
    let small = app.frame(40, 12);
    let mut bytes = vec![];
    screen.paint(&mut bytes, Some(&large), &small).unwrap();
    let moves = String::from_utf8(bytes).unwrap();
    assert!(moves.contains("\x1b[1;1H\x1b[J"));
    assert!(!moves.contains("\x1b[3J"));
    assert!(moves.contains("b1446"));
}

#[test]
fn narrow_help_keeps_command_and_description_separate_after_reflow() {
    let (mut app, _rx) = start();
    app.receive(
        json!({"type":"status","slash_commands":[["/demo","fixture detail"]],"ptt_key":"f4"}),
    );
    enter(&mut app, "/help");
    for w in [80, 26, 100, 24] {
        let rows = app.history.permanent(w, "12h");
        let command = rows
            .iter()
            .position(|row| row.text().contains("/demo"))
            .unwrap();
        assert!(
            rows[command]
                .spans
                .iter()
                .any(|span| span.ink == Ink::Cyan && span.text == "/demo")
        );
        assert!(
            rows[command + usize::from(w < 40)]
                .text()
                .contains("fixture detail")
        );
        assert!(rows.iter().any(|row| row.text().contains("F4")));
    }
}

#[test]
fn plain_mode_speaks_turns_without_terminal_art_or_inapplicable_shortcuts() {
    let (tx, output) = channel();
    let (input, rx) = channel();
    input
        .send(json!({"type":"answer","text":"reply-one"}))
        .unwrap();
    drop(input);
    let mut out = vec![];
    plain::run(
        json!({"input_history":[],"history":[{"role":"assistant","content":"old-reply"}]}),
        tx,
        rx,
        &b"/help\nquestion\n/exit\n"[..],
        &mut out,
        true,
    )
    .unwrap();
    let text = String::from_utf8(out).unwrap();
    assert!(!text.contains(['█', '▐', '❯', '●', '\x1b']));
    assert!(!text.contains("CTRL+ENTER"));
    assert!(text.contains("old-reply") && text.contains("reply-one") && text.contains("/rename"));
    let saved = output
        .try_iter()
        .filter(|v| v["type"] == "input_history")
        .collect::<Vec<_>>();
    assert_eq!(saved.last().unwrap()["text"], "question");
}

#[test]
fn what_is_wrong_at_the_start_is_on_the_first_screen() {
    let (tx, _output) = channel();
    let mut app = App::new(json!({"notice":"Old calls stay."}), tx);
    let shown = screen(&mut app, 80, 24);
    assert!(
        shown.iter().any(|row| row.contains("Old calls stay.")),
        "{shown:?}"
    );
}

#[test]
fn plain_mode_keeps_late_status_events_out_of_the_next_reply() {
    let (tx, _output) = channel();
    let (input, rx) = channel();
    for msg in [
        json!({"type":"notice","text":"ok"}),
        json!({"type":"status","busy":false}),
        json!({"type":"status","model":"demo"}),
        json!({"type":"status","usage":{"tier":"T3","week":{"used":8,"limit":10}}}),
        json!({"type":"status","busy":false}),
        json!({"type":"delta","text":"partial"}),
        json!({"type":"answer","text":"actual-answer"}),
    ] {
        input.send(msg).unwrap();
    }
    drop(input);
    let mut out = vec![];
    plain::run(
        json!({}),
        tx,
        rx,
        &b"/context\n/usage\nquestion\n/exit\n"[..],
        &mut out,
        false,
    )
    .unwrap();
    let text = String::from_utf8(out).unwrap();
    assert!(text.contains("80% used"));
    assert_eq!(text.matches("actual-answer").count(), 1);
}

#[test]
fn config_model_cancel_returns_to_the_filtered_menu_and_current_model() {
    let (mut app, rx) = start();
    enter(&mut app, "/config");
    for c in "/mod".chars() {
        key(&mut app, K::Char(c));
    }
    screen(&mut app, 60, 20);
    key(&mut app, K::Enter);
    assert_eq!(rx.try_recv().unwrap()["text"], "/model");
    app.receive(json!({"type":"picker","id":"models","text":"Model","choices":["other","jarvis"]}));
    screen(&mut app, 60, 20);
    assert!(matches!(&app.panel,Some(app::Panel::Choice(p)) if p.selected==1));
    key(&mut app, K::Esc);
    assert_eq!(
        rx.try_recv().unwrap(),
        json!({"type":"choice","id":"models","choice":null})
    );
    assert!(matches!(app.panel, Some(app::Panel::Settings(_))));
    assert!(screen(&mut app, 60, 20).join("").contains("/ mod"));
    key(&mut app, K::Enter);
    assert_eq!(rx.try_recv().unwrap()["text"], "/model");
}

#[test]
fn status_and_usage_explicit_refresh_do_not_present_stale_data() {
    let (mut app, rx) = start();
    enter(&mut app, "/usage");
    rx.try_recv().unwrap();
    app.receive(json!({"type":"status","usage_text":"before-refresh"}));
    assert!(screen(&mut app, 80, 20).join("").contains("before-refresh"));
    key(&mut app, K::Char('r'));
    assert_eq!(rx.try_recv().unwrap()["text"], "/usage");
    assert!(!screen(&mut app, 80, 20).join("").contains("before-refresh"));
    app.receive(json!({"type":"status","usage_text":"after-refresh"}));
    assert!(screen(&mut app, 80, 20).join("").contains("after-refresh"));
    key(&mut app, K::Left);
    key(&mut app, K::Left);
    assert_eq!(rx.try_recv().unwrap()["text"], "/status");
    app.receive(json!({"type":"status","status_text":"old-session"}));
    key(&mut app, K::Char('R'));
    assert!(!screen(&mut app, 80, 20).join("").contains("old-session"));
}

#[test]
fn short_settings_keep_action_keys_and_scroll_range_visible() {
    let mut config = menu::Config::new(1);
    let data = json!({"status_text":"a\nb\nc\nd\ne\nf"});
    let menu = config.draw(&data, 23, 5);
    let keys = menu.last().unwrap().text();
    assert!(keys.contains("ESC") && keys.contains('/') && keys.contains('↓'));
    config.key(KeyEvent::new(K::Left, M::NONE), &data);
    let page = config.draw(&data, 23, 5);
    assert!(page.last().unwrap().text().contains("1-3/6"));
    config.key(KeyEvent::new(K::End, M::NONE), &data);
    assert!(
        config
            .draw(&data, 23, 5)
            .last()
            .unwrap()
            .text()
            .contains("4-6/6")
    );
}

#[test]
fn numbers_follow_the_chosen_format() {
    assert_eq!(crate::grouped(950), "950");
    assert_eq!(crate::grouped(1_234_567), "1,234,567");
    assert_eq!(
        crate::figures("33,365 tokens · 80.6 TPS", "dot"),
        "33.365 tokens · 80,6 TPS"
    );
    assert_eq!(
        crate::figures("Done. Next, 3:24", "dot"),
        "Done. Next, 3:24"
    );
    assert_eq!(
        crate::figures("33,365 tokens · 80.6 TPS", "none"),
        "33365 tokens · 80.6 TPS"
    );
    let (mut app, rx) = start();
    enter(&mut app, "Count them");
    app.receive(json!({"type":"progress","phase":"generating","estimated_tokens":33365}));
    assert!(screen(&mut app, 80, 24).join("").contains("33,365 tokens"));
    app.receive(json!({"type":"status","number_format":"dot"}));
    assert!(screen(&mut app, 80, 24).join("").contains("33.365 tokens"));
    app.receive(json!({"type":"answer","text":"There are 1,234.","timing":"Done in 6.65s · 80.6 TPS · 03:24"}));
    let page = screen(&mut app, 80, 24).join("\n");
    assert!(
        page.contains("There are 1,234.") && page.contains("6,65s · 80,6 TPS"),
        "{page}"
    );
    rx.try_iter().for_each(drop);
    // Opening settings leaves nothing in the conversation.
    enter(&mut app, "/config");
    assert!(app.panel.is_some());
    key(&mut app, K::Esc);
    key(&mut app, K::Esc);
    let page = screen(&mut app, 80, 24).join("\n");
    assert!(!page.contains("/config"), "{page}");
}

#[test]
fn the_conversation_never_touches_what_surrounds_it() {
    let (mut app, _rx) = start();
    enter(&mut app, "Count them");
    let lines: Vec<_> = (0..60).map(|n| format!("- line {n}")).collect();
    app.receive(json!({"type":"message","text":lines.join("\n")}));
    app.receive(json!({"type":"plan","entries":[{"content":"Count","status":"in_progress"}]}));
    for scrolled in [false, true] {
        if scrolled {
            key(&mut app, K::PageUp);
        }
        let page = screen(&mut app, 80, 34);
        assert!(page[3].starts_with('▁'));
        assert_eq!(page[4].trim(), "", "{page:?}");
        if scrolled {
            // The question stays in view, apart from the lines that scroll below it.
            assert!(page[5].contains("Count them"), "{page:?}");
            assert_eq!(page[6].trim(), "", "{page:?}");
            // The button takes the blank line above the progress line, so nothing below moves.
            let jump = page.iter().position(|row| row.contains("Jump to bottom"));
            assert!(page[jump.unwrap() + 1].contains("… ("), "{page:?}");
        }
    }
    // A small window spends no row on it.
    assert_ne!(screen(&mut app, 80, 14)[4].trim(), "");
}

#[test]
fn waiting_messages_come_back_in_reading_order() {
    let (mut app, rx) = start();
    enter(&mut app, "first");
    enter(&mut app, "change-this");
    for value in ["oldest", "newest"] {
        app.paste(value);
        ctrl(&mut app, 'q');
    }
    assert!(screen(&mut app, 80, 22).join("").contains("change-this"));
    key(&mut app, K::Up);
    // In the order Jarvis would have read them.
    assert_eq!(app.draft.text, "change-this\noldest\nnewest");
    assert_eq!(rx.try_iter().filter(|e| e["type"] == "recall").count(), 3);
}

#[test]
fn picker_pages_move_the_selection_without_shortcutting_approvals() {
    let mut p = menu::Picker::list((0..20).map(|i| i.to_string()).collect());
    p.draw(28, 6);
    p.key(KeyEvent::new(K::PageDown, M::NONE));
    assert_eq!(p.selected, 3);
    p.key(KeyEvent::new(K::PageUp, M::NONE));
    assert_eq!(p.selected, 0);
}

#[test]
fn oversized_and_narrow_name_choices_survive_layout() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"picker","id":2,"text":"fixture","choices":["choice 1","choice 2"]}));
    for h in [1, 2, 3, 4, 5, 6, 7, 8, 12, 18] {
        let page = screen(&mut app, 30, h);
        assert!(page.iter().any(|line| line.contains("choice 1")));
    }
}

#[test]
fn spoken_acceptance_is_visible_without_entering_keyboard_history() {
    let (mut app, rx) = with_recall(json!([]));
    app.receive(json!({"type":"accepted","text":"spoken input"}));
    assert!(screen(&mut app, 80, 20).join("").contains("spoken input"));
    key(&mut app, K::Up);
    assert!(app.draft.text.is_empty() && rx.try_recv().is_err());
}

#[test]
fn rename_never_echoes_a_masked_title() {
    let (mut app, rx) = with_recall(json!([]));
    let hidden = format!("ghp_{}", "x".repeat(30));
    enter(&mut app, &format!("/rename {hidden}"));
    assert!(!screen(&mut app, 100, 20).join("").contains(&hidden));
    assert_eq!(rx.try_recv().unwrap()["text"], "/rename [redacted]");
    assert!(rx.try_recv().is_err());
}

#[test]
fn quoted_local_path_paste_and_file_uris_do_not_allow_controls() {
    let path = if cfg!(windows) {
        r"C:\demo\test image.png"
    } else {
        "/demo/test image.png"
    };
    let quoted = format!("\"{path}\"");
    assert_eq!(draft::media_path(&quoted).unwrap().0["path"], path);
    for invalid in [
        "file:///tmp/a%0A.png",
        "file:///tmp/a%00.png",
        "file:///tmp/a%1B.png",
    ] {
        assert!(draft::media_path(invalid).is_none());
    }
}

#[test]
fn expired_file_results_cannot_complete_a_different_project() {
    let (mut app, _rx) = start();
    app.tasks.files.push("test.rs".into());
    app.paste("@tes");
    assert!(!app.suggestions.is_empty());
    app.receive(json!({"type":"status","trusted":false,"folder":"new"}));
    assert!(app.suggestions.is_empty());
    key(&mut app, K::Tab);
    assert_eq!(app.draft.text, "@tes");
}

#[test]
fn input_edits_during_a_drag_invalidate_old_utf8_offsets() {
    let (mut app, _rx) = start();
    app.paste("abcde");
    let frame = app.frame(80, 20);
    let down = MouseEvent {
        kind: Mouse::Down(MouseButton::Left),
        row: frame.cursor.unwrap().0 as u16,
        column: 6,
        modifiers: M::NONE,
    };
    app.mouse(down, &frame);
    ctrl(&mut app, 'c');
    app.paste("界");
    let next = app.frame(80, 20);
    app.mouse(
        MouseEvent {
            kind: Mouse::Drag(MouseButton::Left),
            column: 2,
            ..down
        },
        &next,
    );
    assert!(app.draft.range().is_empty());
}

#[test]
fn disabled_attachments_keep_pasted_file_names_as_editable_text() {
    let (mut app, rx) = start();
    app.receive(json!({"type":"status","attachments":false}));
    let path = if cfg!(windows) {
        r"C:\demo\picture.png"
    } else {
        "/demo/picture.png"
    };
    app.paste(path);
    assert_eq!(app.draft.text, path);
    assert!(!app.draft.has_media());
    assert!(rx.try_recv().is_err());
}

#[test]
fn repeated_ptt_keys_do_not_retoggle_and_escape_cancels_recording() {
    let (mut app, rx) = start();
    app.receive(json!({"type":"status","ptt_key":"f4","ptt_recording":true}));
    app.key(
        KeyEvent::new_with_kind(K::F(4), M::NONE, crossterm::event::KeyEventKind::Repeat),
        80,
        20,
    );
    assert!(rx.try_recv().is_err());
    key(&mut app, K::Esc);
    assert_eq!(rx.try_recv().unwrap(), json!({"type":"cancel"}));
}

#[test]
fn interrupted_pending_message_cannot_be_recalled_mid_cancellation() {
    let (mut app, rx) = start();
    enter(&mut app, "task");
    app.paste("next");
    modified(&mut app, K::Enter, M::CONTROL);
    assert_eq!(rx.try_iter().last().unwrap()["type"], "send_now");
    key(&mut app, K::Esc);
    assert_eq!(rx.try_recv().unwrap()["type"], "cancel");
    key(&mut app, K::Up);
    assert!(app.draft.text.is_empty());
    assert!(rx.try_recv().is_err());
}

#[test]
fn short_panels_retain_room_for_review_and_visible_action() {
    let (mut app, rx) = start();
    app.receive(json!({"type":"approval","id":2,"text":"x","choices":["allow","deny"]}));
    let page = screen(&mut app, 30, 3);
    assert!(page.join("").contains("x"));
    key(&mut app, K::Char('y'));
    screen(&mut app, 2, 3);
    key(&mut app, K::Enter);
    assert!(rx.try_recv().is_err());
}

#[test]
fn initial_anchor_and_smaller_frames_never_scroll_a_second_screenful() {
    let (mut app, _rx) = start();
    let s = Screen {
        anchor: true,
        enhanced: true,
        palette: Palette::Indexed,
        color: false,
        kitty: true,
    };
    let large = app.frame(80, 24);
    let small = app.frame(40, 8);
    for (previous, current) in [(None, &large), (Some(&large), &small)] {
        let mut out = vec![];
        s.paint(&mut out, previous, current).unwrap();
        assert!(!out.contains(&b'\n'));
    }
}

#[test]
fn monochrome_settings_mark_the_active_tab_while_scrolling() {
    let mut config = menu::Config::new(0);
    let data = json!({"status_text":"one\ntwo\nthree\nfour"});
    config.key(KeyEvent::new(K::Down, M::NONE), &data);
    let rows = config.draw(&data, 60, 5);
    let mut bytes = Vec::new();
    draw(&mut bytes, &rows[0], false, Palette::Indexed, true).unwrap();
    assert!(bytes.windows(4).any(|s| s == b"\x1b[7m"));
}

#[test]
fn configured_named_key_works_even_when_it_normally_paginates() {
    let (mut app, rx) = start();
    app.receive(json!({"type":"status","ptt_key":"c-pageup"}));
    modified(&mut app, K::PageUp, M::CONTROL);
    assert_eq!(rx.try_recv().unwrap()["type"], "ptt");
}

#[test]
fn draft_selection_is_not_overwritten_by_a_second_simulated_caret() {
    let (mut app, _rx) = start();
    app.paste("界");
    modified(&mut app, K::Left, M::SHIFT);
    let frame = app.frame(40, 12);
    assert!(frame.cursor.is_none());
}

#[test]
fn slash_help_and_setting_keys_reject_disabled_voice_actions() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"status","no_voice":true}));
    app.paste("/wa");
    assert!(app.suggestions.is_empty());
    ctrl(&mut app, 'c');
    enter(&mut app, "/config");
    for c in "/wake".chars() {
        key(&mut app, K::Char(c));
    }
    screen(&mut app, 80, 22);
    let Some(app::Panel::Settings(c)) = &app.panel else {
        panic!()
    };
    assert!(c.hit.is_empty());
}

#[test]
fn limited_terminals_and_explicit_accessibility_requests_use_the_line_reader() {
    for name in ["dumb", "DUMB", "unknown", "vt100", "emacs"] {
        assert!(!inline_terminal(&json!({}), name, true));
    }
    assert!(!inline_terminal(&json!({}), "xterm", false));
    assert!(!inline_terminal(
        &json!({"screen_reader":true}),
        "xterm",
        true
    ));
    assert!(!inline_terminal(&json!({"plain":true}), "xterm", true));
    assert!(inline_terminal(&json!({}), "xterm-kitty", true));
    assert!(inline_terminal(&json!({}), "xterm-256color", true));
}

#[test]
fn plain_trust_review_precedes_any_chat_input_and_redirects_fail_closed() {
    for interactive in [true, false] {
        let (tx, output) = channel();
        let (input, rx) = channel();
        input.send(json!({"type":"approval","id":"a","text":"Trust project?","choices":["once","deny"]})).unwrap();
        if interactive {
            input.send(json!({"type":"status","trusted":true})).unwrap();
            input.send(json!({"type":"answer","text":"reply"})).unwrap();
        }
        drop(input);
        let mut out = vec![];
        plain::run(
            json!({"trusted":false}),
            tx,
            rx,
            &b"1\nfirst turn\n/exit\n"[..],
            &mut out,
            interactive,
        )
        .unwrap();
        let first = output.try_recv().unwrap();
        assert_eq!(first["type"], "approval");
        if interactive {
            assert_eq!(first["choice"], "once");
            assert_eq!(output.try_recv().unwrap()["text"], "first turn");
        } else {
            assert_eq!(first["choice"], "deny");
            assert!(!output.try_iter().any(|e| e["type"] == "submit"));
        }
    }
}

#[test]
fn plain_resume_prints_the_loaded_conversation_before_the_next_prompt() {
    let (tx, _output) = channel();
    let (input, rx) = channel();
    input.send(json!({"type":"status","history":[{"role":"user","content":"original question"},{"role":"assistant","content":"saved reply"}]})).unwrap();
    drop(input);
    let mut out = vec![];
    plain::run(
        json!({}),
        tx,
        rx,
        &b"/resume s\n/exit\n"[..],
        &mut out,
        true,
    )
    .unwrap();
    let out = String::from_utf8(out).unwrap();
    assert!(out.contains("original question") && out.contains("saved reply"));
}

#[test]
fn plain_terminal_can_end_a_silent_turn_with_idle_status() {
    let (tx, output) = channel();
    let (input, rx) = channel();
    input.send(json!({"type":"status","busy":false})).unwrap();
    drop(input);
    let mut out = vec![];
    plain::run(json!({}), tx, rx, &b"first\n/exit\n"[..], &mut out, true).unwrap();
    assert_eq!(output.try_recv().unwrap()["text"], "first");
    assert_eq!(output.try_recv().unwrap()["type"], "exit");
}

#[test]
fn long_prompted_name_paste_is_never_sent_to_persistent_history() {
    let (mut app, rx) = with_recall(json!([]));
    enter(&mut app, "/rename");
    enter(&mut app, &"x".repeat(510));
    let name = rx.try_recv().unwrap();
    assert_eq!(name["type"], "submit");
    assert!(cells(name["text"].as_str().unwrap()) <= 48);
    assert!(rx.try_recv().is_err());
}

#[test]
fn compact_permission_menu_can_confirm_an_identifiable_action() {
    let (mut app, rx) = start();
    app.receive(
        json!({"type":"approval","id":"q","text":"test","choices":["once","session","deny"]}),
    );
    key(&mut app, K::Char('a'));
    let page = screen(&mut app, 20, 10);
    assert!(page.join("").contains("[A]"));
    key(&mut app, K::Enter);
    assert_eq!(rx.try_recv().unwrap()["choice"], "session");
}

#[test]
fn basic_vt_paint_and_exit_do_not_require_enhanced_terminal_support() {
    let (mut app, _rx) = start();
    let s = Screen {
        anchor: false,
        enhanced: false,
        palette: Palette::Indexed,
        color: false,
        kitty: false,
    };
    let frame = app.frame(40, 10);
    let mut out = vec![];
    s.paint(&mut out, None, &frame).unwrap();
    s.leave(&mut out, 10).unwrap();
    s.transcript(&mut out, &mut app, 40).unwrap();
    let output = String::from_utf8(out).unwrap();
    assert!(output.contains("\x1b[1;1H\x1b[J"));
    assert!(!output.contains("?2026") && !output.contains("133;"));
}

#[test]
fn pasted_paths_from_clipboard_remain_editable_when_media_is_disabled() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"status","attachments":false}));
    let path = if cfg!(windows) {
        r"C:\demo\picture.png"
    } else {
        "/demo/picture.png"
    };
    app.local(platform::Local::Media(json!({"path":path}), false, 0));
    assert_eq!(app.draft.text, path);
    assert!(!app.draft.has_media());
}

#[test]
fn busy_footer_keeps_the_capture_indicator_visible() {
    for width in [15, 40, 110] {
        for (data, tag) in [
            (json!({"voice":"listening"}), "MIC"),
            (json!({"ptt_recording":true}), "REC"),
        ] {
            let row = crate::status::footer(&data, width, false, Some("Working"));
            assert!(row.text().contains(tag), "{width} {tag}");
            assert!(row.width <= width);
        }
    }
}

#[test]
fn narrow_banner_keeps_the_project_name_and_wide_banner_shows_the_path() {
    let data = json!({"folder":"work/long-parent-directory/東京-project","model":"Fixture","effort":"high"});
    for width in [25, 32, 38, 39, 48, 80] {
        let line = status::banner(&data, width)[2].text();
        assert!(line.ends_with("東京-project"), "{width}: {line}");
        assert!(cells(&line) <= width);
        if width == 80 {
            assert!(line.contains("work/long-parent-directory/東京-project"));
        }
    }
}

#[test]
fn settings_keep_key_actions_readable_at_thirty_two_columns() {
    let mut config = menu::Config::new(1);
    let data = json!({"effort":"high"});
    let keys = config.draw(&data, 32, 8).pop().unwrap().text();
    assert!(
        keys.contains("↓ items") && keys.contains("/ search") && keys.contains("ESC"),
        "{keys}"
    );
    config.key(KeyEvent::new(K::Down, M::NONE), &data);
    let keys = config.draw(&data, 32, 8).pop().unwrap().text();
    assert!(
        keys.contains("→ open") && keys.contains("/ search") && keys.contains("ESC"),
        "{keys}"
    );
}

#[test]
fn wsl_counters_never_look_like_host_metrics_even_in_a_narrow_footer() {
    let data = json!({"mode":"ask","context_pct":30,"resources":{"scope":"WSL","cpu":14,"ram":75,"gpu":22,"vram":13}});
    let full = status::footer(&data, 150, false, None).text();
    for label in ["WSL CPU 14%", "WSL RAM 75%", "WSL GPU 22%", "WSL VRAM 13%"] {
        assert!(full.contains(label), "{full}");
    }
    assert!(full.contains("CTX 30%") && !full.contains("WSL CTX"));
    for width in 1..150 {
        let line = status::footer(&data, width, false, None).text();
        assert!(cells(&line) <= width);
        for label in ["CPU", "RAM", "GPU", "VRAM"] {
            if line.split_whitespace().any(|word| word == label) {
                assert!(line.contains(&format!("WSL {label}")), "{line}");
            }
        }
    }
}

#[test]
fn muted_settings_show_wake_state_without_an_action() {
    let (mut app, rx) = start();
    app.receive(json!({"type":"status","no_voice":true}));
    enter(&mut app, "/config");
    for width in [32, 80, 144] {
        let rows = screen(&mut app, width, 24);
        let row = rows
            .iter()
            .find(|line| line.contains("Wake listening"))
            .unwrap();
        assert!(row.contains("off") && !row.contains('›'));
    }
    for c in "/wake".chars() {
        key(&mut app, K::Char(c));
    }
    key(&mut app, K::Enter);
    assert!(
        screen(&mut app, 80, 24)
            .iter()
            .any(|row| row.contains("Wake listening") && row.contains("off"))
    );
    assert!(rx.try_iter().all(|e| e["type"] != "submit"));
    let mut menu = menu::Config::new(1);
    let data = json!({"no_voice":true});
    assert!(menu.plain(&data)[1].contains("Wake listening"));
    assert!(matches!(menu.number(2, &data), menu::Action::Stay));
    assert!(menu.plain(&data)[1].contains("off"));
}

#[test]
fn resizing_a_live_session_preserves_edit_position_scroll_and_menu_focus() {
    let (mut app, rx) = start();
    let sizes = [
        (112, 32),
        (168, 32),
        (168, 48),
        (80, 48),
        (80, 14),
        (38, 14),
        (38, 28),
        (96, 28),
        (112, 32),
    ];
    let draft = "First line of the draft with Café and 東京.\nSecond line near the cursor end.";
    app.paste(draft);
    for _ in 0..4 {
        key(&mut app, K::Left);
    }
    for (w, h) in sizes {
        let rows = screen(&mut app, w, h);
        let (y, x) = app.frame(w, h).cursor.unwrap();
        assert_eq!(rows[y].chars().skip(x).collect::<String>(), "end.");
        assert!(rows[y].ends_with("cursor end."));
        assert_eq!(app.draft.text, draft);
    }
    app.paste("test ");
    key(&mut app, K::Enter);
    assert_eq!(
        rx.recv().unwrap()["text"],
        draft.replace("cursor end.", "cursor test end.")
    );
    let body = (1..=60)
        .map(|i| format!("Row {i:02} holds its position.\n\n"))
        .collect::<String>();
    app.receive(json!({"type":"delta","accepted":true,"text":body}));
    let page = app.frame(112, 32);
    app.key(KeyEvent::new(K::PageUp, M::NONE), 112, page.history.len());
    let first = |rows: Vec<String>| rows.into_iter().find(|s| s.contains("Row ")).unwrap();
    let anchor = first(screen(&mut app, 112, 32));
    app.receive(json!({"type":"answer","text":body}));
    for (w, h) in sizes {
        assert_eq!(first(screen(&mut app, w, h)), anchor);
    }
    modified(&mut app, K::End, M::CONTROL);
    assert!(
        screen(&mut app, 112, 32)
            .iter()
            .any(|s| s.contains("Row 60"))
    );
    enter(&mut app, "/config");
    screen(&mut app, 112, 32);
    for _ in 0..4 {
        key(&mut app, K::Down);
    }
    for (w, h) in sizes {
        let rows = screen(&mut app, w, h);
        assert!(rows.iter().any(|s| s.contains("❯ Time format")));
    }
    key(&mut app, K::Right);
    assert!(
        screen(&mut app, 112, 32)
            .iter()
            .any(|s| s.contains("12-hour"))
    );
    key(&mut app, K::Esc);
    assert!(
        screen(&mut app, 112, 32)
            .iter()
            .any(|s| s.contains("❯ Time format"))
    );
}

#[test]
fn sudo_program_flags_stay_visible_while_stdin_password_flags_are_masked() {
    assert!(!text::credential("sudo pacman -Syu"));
    assert!(!text::credential("sudo -u root pacman -Syu"));
    assert!(!text::credential("sudo -- pacman -Syu"));
    assert_eq!(text::masked("sudo pacman -Syu"), "sudo pacman -Syu");
    assert!(text::credential("echo pw | sudo -S true"));
    assert!(text::credential("sudo -S $SECRET"));
    assert!(text::credential("sudo --stdin < /dev/null"));
    assert_eq!(text::masked("sudo -S $SECRET"), "[redacted]");
}

#[test]
fn timers_include_hours_for_long_turns() {
    assert_eq!(jarvis_contracts::words::duration(42), "42s");
    assert_eq!(jarvis_contracts::words::duration(65), "1m 5s");
    assert_eq!(jarvis_contracts::words::duration(3600), "1h 0m 0s");
    assert_eq!(jarvis_contracts::words::duration(6241), "1h 44m 1s");
    assert_eq!(
        timing(
            &json!({"elapsed": 6241.5, "clock": "14:05"}),
            Duration::ZERO,
            None
        ),
        "Done in 1h 44m 2s · 14:05"
    );
    assert_eq!(
        timing(
            &json!({"elapsed": 3600.0, "clock": "14:05"}),
            Duration::ZERO,
            None
        ),
        "Done in 1h 0m 0s · 14:05"
    );
}

#[test]
fn polish_approval_threshold_and_trust() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"approval","text":"Run local shell \"echo hello\" outside a sandbox?","choices":["once","session","deny"],"id":1}));
    for h in (1..=24).chain((1..=24).rev()) {
        let rows = screen(&mut app, 40, h).join("\n");
        assert_eq!(rows.contains("Version:"), h >= 15, "{h} {rows}");
        if h >= 11 {
            for part in ["echo hello", "sandbox?", "[Y]", "[A]", "[N]", "ESC"] {
                assert!(rows.contains(part), "{h} {rows}");
            }
            assert!(!rows.contains("PGDN"));
        }
    }
    let (tx, _rx) = channel();
    let mut app = App::new(json!({"trusted":false}), tx);
    app.receive(json!({"type":"approval","text":"Trust folder /some/long/path/project?\nTrust is saved for future sessions until revoked. Only trust files and instructions you recognize.","choices":["Trust this folder","deny"],"id":2}));
    let rows = screen(&mut app, 40, 12).join("\n");
    assert!(
        !rows.contains("Version:") && !rows.contains("PGDN") && !rows.contains("Ask"),
        "{rows}"
    );
    assert!(rows.contains("project") && rows.contains("recognize."));
}

#[test]
fn polish_settings_focus_and_search() {
    let (mut app, _rx) = start();
    enter(&mut app, "/config");
    key(&mut app, K::Down);
    key(&mut app, K::Enter);
    for (w, h) in [(50, 12), (100, 30), (31, 11)] {
        let rows = screen(&mut app, w, h);
        assert!(
            rows.iter().any(|s| s.contains("Thinking effort")),
            "{rows:?}"
        );
        assert!(rows.iter().any(|s| s.contains("High  Current")));
        if h >= 12 {
            assert_eq!(rows[3], "▁".repeat(w));
        }
    }
    key(&mut app, K::Esc);
    for c in "/nothing".chars() {
        key(&mut app, K::Char(c));
    }
    let rows = screen(&mut app, 44, 7).join("\n");
    assert!(
        rows.contains("nothing▏") && rows.contains("No matches"),
        "{rows}"
    );
}
#[test]
fn polish_search_modifiers_and_clipping() {
    let (mut app, _rx) = start();
    enter(&mut app, "/config");
    for c in "/model".chars() {
        key(&mut app, K::Char(c));
    }
    ctrl(&mut app, 'u');
    modified(&mut app, K::Char('x'), M::ALT);
    assert!(screen(&mut app, 40, 12).join("").contains("/ ▏"));
    for c in "abcdefghijklmnopqrstuvwxyz".chars() {
        key(&mut app, K::Char(c));
    }
    let rows = screen(&mut app, 24, 18).join("");
    assert!(rows.contains("/ …") && rows.contains("xyz▏"));
}

#[test]
fn polish_model_keys_and_hint_ink() {
    let (mut app, _rx) = start();
    app.data["model"] = json!("sample-model");
    app.receive(json!({"type":"picker","id":1,"text":"Model","choices":["other","sample-model"]}));
    let rows = screen(&mut app, 25, 20).join("\n");
    assert!(
        rows.contains("ESC") && rows.contains("sample-model  Current"),
        "{rows}"
    );
    for row in [
        menu::hints("↑↓ move  ENTER select  ESC cancel", 40),
        menu::hints("CTRL+C exit", 20),
    ] {
        let mut bytes = vec![];
        draw(&mut bytes, &row, true, Palette::Indexed, true).unwrap();
        assert_eq!(row.spans[0].ink, Ink::Plain, "{bytes:?}");
        assert_eq!(row.spans[1].ink, Ink::Muted);
    }
}

#[test]
fn polish_draft_content_and_overflow() {
    let (mut app, _rx) = start();
    let sample = "testing a normal draft at a narrow terminal width";
    app.paste(sample);
    for code in [K::Home, K::End] {
        key(&mut app, code);
        let rows = screen(&mut app, 23, 7).join("\n");
        assert!(
            rows.contains("❯ testing") && rows.contains("terminal width"),
            "{rows}"
        );
        assert_eq!(app.draft.text, sample);
    }
    app.paste(&" word".repeat(80));
    assert!(screen(&mut app, 23, 7).join("").contains('↑'));
    key(&mut app, K::Home);
    assert!(screen(&mut app, 23, 7).join("").contains('↓'));
    let (mut app, _rx) = start();
    app.paste(&"body\n".repeat(21));
    key(&mut app, K::Home);
    app.paste("X");
    let rows = screen(&mut app, 18, 6).join("");
    assert!(
        rows.contains("lines]") && rows.contains("X[Pasted"),
        "{rows}"
    );
}

#[test]
fn polish_cancel_suppresses_late_suggestions() {
    let (mut app, _rx) = start();
    enter(&mut app, "wait");
    app.receive(json!({"type":"delta","accepted":true,"text":"partial result"}));
    app.paste("draft @example_");
    key(&mut app, K::Esc);
    app.receive(json!({"type":"answer","cancelled":true,"text":""}));
    app.local(platform::Local::Files(
        "demo".into(),
        vec!["example_file".into()],
    ));
    let rows = screen(&mut app, 40, 9).join("\n");
    assert!(
        rows.contains("Interrupted")
            && !rows.contains("example_file")
            && rows.contains("draft @example_"),
        "{rows}"
    );
    key(&mut app, K::Tab);
    assert!(app.draft.text.contains("example_file"));
}

#[test]
fn polish_tool_groups_expand_without_hiding_failures() {
    let (mut app, _rx) = start();
    for (outcome, name) in [
        ("ok", "one"),
        ("ok", "two"),
        ("blocked", "three"),
        ("failed", "four"),
        ("uncertain", "five"),
    ] {
        app.receive(json!({"type":"tool","name":"read_file","outcome":outcome,"action":"Read file","text":format!("{outcome} {name}"),"detail":format!("result {name}")}));
    }
    let body = screen(&mut app, 80, 24).join("\n");
    for label in ["Read 2 files", "ctrl+o", "blocked", "failed", "uncertain"] {
        assert!(body.contains(label), "{body}");
    }
    ctrl(&mut app, 'o');
    let body = screen(&mut app, 80, 24).join("\n");
    assert!(body.find("result one").unwrap() < body.find("result two").unwrap());
}

#[test]
fn polish_help_starts_at_top_and_jump_tracks_label() {
    let (mut app, _rx) = start();
    enter(&mut app, "/help");
    let rows = screen(&mut app, 80, 14);
    assert!(rows.iter().any(|s| s.contains("Commands")), "{rows:?}");
    let frame = app.frame(40, 14);
    let y = frame
        .rows
        .iter()
        .position(|r| r.text().contains("Ctrl+End"))
        .unwrap();
    app.mouse(
        MouseEvent {
            kind: Mouse::Down(MouseButton::Left),
            column: 20,
            row: y as u16,
            modifiers: M::NONE,
        },
        &frame,
    );
    assert!(!app.history.reading());
}

#[test]
fn polish_resize_growth_never_replays_live_rows_into_history() {
    let (mut app, _rx) = start();
    let s = Screen {
        anchor: true,
        enhanced: true,
        palette: Palette::Indexed,
        color: true,
        kitty: false,
    };
    app.history.push(Role::Reply, "unique-reply");
    let small = app.frame(40, 12);
    let wide = app.frame(80, 12);
    let mut bytes = vec![];
    s.paint(&mut bytes, Some(&small), &wide).unwrap();
    assert!(!bytes.contains(&b'\n'));
}

#[test]
fn emitted_footer_uses_terminal_foreground_and_resets_each_full_reading() {
    for truecolor in [Palette::TrueColor, Palette::Indexed, Palette::Ansi] {
        for (pct, code) in [(79, "2"), (80, "33"), (99, "33"), (100, "31")] {
            let row = status::footer(
                &json!({"mode":"ask","context_pct":pct,"resources":{"ram":{"used_gb":pct,"total_gb":100,"percent":pct}}}),
                120,
                false,
                None,
            );
            let mut bytes = vec![];
            draw(&mut bytes, &row, true, truecolor, true).unwrap();
            let s = String::from_utf8(bytes).unwrap();
            assert!(s.contains("\x1b[2mAsk"), "{s:?}");
            assert!(
                s.contains("\x1b[0mSHIFT+TAB\x1b[0m\x1b[2m to cycle)"),
                "{s:?}"
            );
            for reading in [format!("{pct}%"), format!("{pct}/100 GB ({pct}%)")] {
                assert!(
                    s.contains(&format!("\x1b[{code}m{reading}\x1b[0m")),
                    "{s:?}"
                );
            }
            let mut plain = vec![];
            draw(&mut plain, &row, false, truecolor, true).unwrap();
            assert_eq!(String::from_utf8(plain).unwrap(), row.text());
        }
    }
}

#[test]
fn usage_arrows_move_by_metric_across_resize() {
    let (mut app, _rx) = start();
    enter(&mut app, "/usage");
    app.receive(json!({"type":"status","usage":{"five_hours":{"used":333,"limit":1000},"week":{"used":444,"limit":1000},"upload":{"used":11,"limit":100},"download":{"used":22,"limit":100}}}));
    let rows = screen(&mut app, 40, 12).join("\n");
    assert!(rows.contains("Five hours") && rows.contains("333"));
    key(&mut app, K::Down);
    for (label, amount) in [("Weekly", "444"), ("Uploads", "11%"), ("Downloads", "22%")] {
        key(&mut app, K::Down);
        for (w, h) in [(40, 12), (31, 20), (145, 9)] {
            let rows = screen(&mut app, w, h).join("\n");
            assert!(rows.contains(label) && rows.contains(amount), "{rows}");
            assert!(!rows.contains("Five hours"), "{rows}");
        }
    }
}

#[test]
fn monochrome_markdown_distinguishes_emphasis_and_code() {
    let rows = markdown("# Title\n\n*em* **strong** `code`").wrap(40, "● ", Ink::Cyan);
    let mut bytes = vec![];
    for row in rows {
        draw(&mut bytes, &row, false, Palette::Indexed, true).unwrap();
    }
    let s = String::from_utf8(bytes).unwrap();
    for tag in [
        "\x1b[1;4mTitle",
        "\x1b[3mem",
        "\x1b[1mstrong",
        "\x1b[7mcode",
    ] {
        assert!(s.contains(tag), "{s:?}");
    }
    assert!(!s.contains("[36m"));
}

#[test]
fn paragraph_anchor_survives_reflow_of_soft_breaks() {
    let mut history = History::default();
    let answer = (0..80)
        .map(|i| {
            format!("Paragraph {i:02} starts here and\ncontinues on the same logical line.\n\n")
        })
        .collect::<String>();
    history.delta(&answer);
    history.scroll(-42);
    let start = history.page(40, 10, "24h").rows[0].start;
    for width in [120, 65, 28, 40] {
        let page = history.page(width, 10, "24h");
        assert!(page.rows[0].start <= start && page.rows[1].start > start);
    }
}

#[test]
fn header_thresholds_hold_in_both_directions_with_update() {
    let (mut app, _rx) = start();
    for config in [false, true] {
        if config {
            enter(&mut app, "/config");
        }
        for target in ["", "b1500", ""] {
            app.receive(json!({"type":"status","update_target":target}));
            for h in [11, 12, 16, 12, 11] {
                for w in [37, 38, 80, 38, 37] {
                    let rows = screen(&mut app, w, h);
                    assert_eq!(rows[0].contains("Version:"), h >= 12);
                    if h >= 12 {
                        assert_eq!(
                            rows[0].contains("▄███▄"),
                            w >= 38 && (target.is_empty() || w == 80)
                        );
                        assert_eq!(rows[3], "▁".repeat(w));
                        if !target.is_empty() {
                            assert!(rows[0].contains("restart to update"));
                        }
                    }
                }
            }
        }
    }
}

#[test]
fn new_geometry_invalidates_old_clicks_and_review_offsets() {
    let (mut app, rx) = start();
    app.receive(json!({"type":"approval","id":8,"text":"Allow command?","choices":["once","session","deny"]}));
    let old = app.frame(40, 12);
    let y = old
        .rows
        .iter()
        .position(|r| r.text().contains("[Y]"))
        .unwrap();
    let new = app.frame(80, 20);
    app.mouse(
        MouseEvent {
            kind: Mouse::Down(MouseButton::Left),
            column: 4,
            row: y as u16,
            modifiers: M::NONE,
        },
        &old,
    );
    key(&mut app, K::Enter);
    assert_eq!(rx.try_recv().unwrap()["choice"], "deny");
    assert_eq!(new.width, 80);
}

#[test]
fn approval_never_forgets_a_visible_choice_to_show_idle_rules() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"approval","text":"Line 1\nLine 2\nLine 3\nLine 4\nLine 5\nLine 6","id":1,"choices":["once","session","deny"]}));
    for h in 11..=24 {
        let body = screen(&mut app, 40, h).join("\n");
        assert!(
            body.contains("Line 6") && !body.contains("PGDN"),
            "{h} {body}"
        );
    }
}

#[test]
fn tiny_approval_keeps_a_way_out_when_allow_was_selected() {
    let (mut app, rx) = start();
    app.receive(json!({"type":"approval","text":"Perform task?","id":1,"choices":["once","session","deny"]}));
    screen(&mut app, 40, 12);
    key(&mut app, K::Char('y'));
    for h in [1, 2] {
        let rows = screen(&mut app, 40, h).join("\n");
        assert!(rows.contains("Deny") || rows.contains("ESC"), "{rows}");
        key(&mut app, K::Enter);
        assert!(rx.try_recv().is_err());
    }
    key(&mut app, K::Esc);
    assert_eq!(rx.try_recv().unwrap()["choice"], "deny");
}

#[test]
fn ansi_only_sessions_use_basic_question_and_selection_colors() {
    let mut row = Row::new("prompt", Ink::Plain);
    row.question = true;
    row.push(" selected", Ink::Selected);
    let mut bytes = vec![];
    draw(&mut bytes, &row, true, Palette::Ansi, true).unwrap();
    let s = String::from_utf8(bytes).unwrap();
    assert!(
        s.contains("\x1b[40;37m") && s.contains("\x1b[7m") && !s.contains("48;5;"),
        "{s:?}"
    );
}

#[test]
fn narrow_resume_shows_distinct_ids_and_confirms_the_exact_choice() {
    let (mut app, rx) = start();
    let choices = [
        "A session with a long name · #12345678 · 2026-01-01 13:55 · Conversation 111 tokens",
        "A session with a long name · #12345679 · 2026-01-01 13:56 · Conversation 222 tokens",
    ];
    app.receive(json!({"type":"picker","id":2,"text":"Resume","choices":choices}));
    for w in [25, 40, 80, 120, 25] {
        let rows = screen(&mut app, w, 20).join("\n");
        assert!(
            rows.contains("#12345678")
                && rows.contains("#12345679")
                && rows.contains(" 111")
                && rows.contains("13:55"),
            "{rows}"
        );
    }
    key(&mut app, K::Down);
    key(&mut app, K::Enter);
    assert_eq!(rx.try_recv().unwrap()["choice"], choices[1]);
}

#[test]
fn plain_report_ignores_previous_answer_status_and_preserves_cancelled_text() {
    let (tx, rx) = channel();
    let (input, events) = channel();
    for event in [
        json!({"type":"delta","accepted":true,"text":"kept words"}),
        json!({"type":"answer","text":"","cancelled":true}),
        json!({"type":"status","session_id":"last","context_pct":3,"background":true}),
        json!({"type":"status","session_id":"correct","gateway":"fixture","context_pct":5}),
    ] {
        input.send(event).unwrap();
    }
    drop(input);
    let mut out = vec![];
    plain::run(
        json!({"plain":true}),
        tx,
        events,
        &b"test\n/status\n/exit\n"[..],
        &mut out,
        true,
    )
    .unwrap();
    let body = String::from_utf8(out).unwrap();
    assert!(
        body.contains("correct") && body.contains("kept words") && body.contains("Interrupted"),
        "{body}"
    );
    assert!(rx.try_iter().any(|e| e["text"] == "/status"));
}

#[test]
fn disabled_keybinding_colors_still_preserve_indexed_and_truecolor_selections() {
    for (palette, band, selected) in [
        (
            Palette::TrueColor,
            "48;2;35;35;49",
            "38;2;238;234;255;48;2;56;51;84",
        ),
        (Palette::Indexed, "48;5;235", "97;48;5;60"),
    ] {
        let mut row = Row::new("text", Ink::Plain);
        row.question = true;
        row.push("active", Ink::Selected);
        let mut bytes = vec![];
        draw(&mut bytes, &row, true, palette, true).unwrap();
        let s = String::from_utf8(bytes).unwrap();
        assert!(s.contains(band) && s.contains(selected) && s.ends_with("\x1b[0m"));
        let mut plain = vec![];
        draw(&mut plain, &row, false, palette, true).unwrap();
        assert_eq!(plain, b"text\x1b[7mactive\x1b[27m");
    }
}

#[test]
fn grouped_reads_identify_files_without_disclosing_detail_or_combining_reviews() {
    let (mut app, _rx) = start();
    let read = |name: &str| json!({"type":"tool","name":"read_file","outcome":"ok","target":name,"text":format!("✓ Read file · {name}"),"detail":"private body"});
    app.receive(read("first.rs"));
    app.receive(read("second.rs"));
    let rows = screen(&mut app, 80, 22).join("\n");
    assert!(
        rows.contains("first.rs") && rows.contains("second.rs") && !rows.contains("private body"),
        "{rows}"
    );
    app.receive(json!({"type":"approval","id":9,"text":"Read another?","choices":["once","deny"]}));
    screen(&mut app, 80, 22);
    key(&mut app, K::Esc);
    app.receive(read("third.rs"));
    let rows = screen(&mut app, 80, 22).join("\n");
    assert!(rows.contains("Read 2 files") && rows.contains("third.rs") && !rows.contains("Read 3"));
}

#[test]
fn approval_keys_keep_their_own_foreground_and_deny_is_focused() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"approval","id":1,"text":"Review?","choices":["once","deny"]}));
    let frame = app.frame(40, 12);
    for label in ["[N]", "[Y]", "ESC", "ENTER"] {
        assert!(
            frame
                .rows
                .iter()
                .flat_map(|r| &r.spans)
                .any(|s| s.text.contains(label) && s.ink == Ink::Plain)
        );
    }
    assert!(
        frame
            .rows
            .iter()
            .flat_map(|r| &r.spans)
            .any(|s| s.text == "Deny" && s.ink == Ink::Active)
    );
}

#[test]
fn incomplete_review_only_advertises_available_controls() {
    let (mut app, rx) = start();
    app.receive(json!({"type":"approval","text":format!("Review?\n{}end","more\n".repeat(12)),"choices":["once","session","deny"],"id":5}));
    screen(&mut app, 40, 12);
    key(&mut app, K::Char('y'));
    let page = screen(&mut app, 40, 12).join("\n");
    assert!(
        page.contains("PGDN")
            && page.contains("review")
            && page.contains("ESC")
            && !page.contains("ENTER"),
        "{page}"
    );
    key(&mut app, K::Enter);
    assert!(rx.try_recv().is_err());
    key(&mut app, K::PageDown);
    let last = screen(&mut app, 40, 12).join("\n");
    assert!(last.contains("ENTER") && last.contains("end"), "{last}");
}

#[test]
fn folder_review_starts_at_the_top_with_the_safe_answer_selected() {
    let (tx, rx) = channel();
    let mut app = App::new(json!({"trusted":false}), tx);
    let about = "Jarvis can then read and edit the files here.";
    let ask = json!({"type":"approval","text":format!("Trust folder /home/me/game?\n{about}"),"choices":["deny","Trust this folder"],"id":2});
    app.receive(ask);
    let rows = screen(&mut app, 80, 30);
    let rule = "─".repeat(80);
    let expected = [
        "",
        rule.as_str(),
        " Trust this folder?",
        "",
        " /home/me/game",
        "",
        &format!(" {about}"),
        "",
        " ❯ No, exit",
        "   Yes, I trust this folder",
        "",
        " enter to confirm · esc to cancel",
    ];
    assert_eq!(rows[..12], expected);
    assert!(rows[12..].iter().all(String::is_empty), "{rows:?}");
    key(&mut app, K::Down);
    screen(&mut app, 80, 30);
    key(&mut app, K::Enter);
    assert_eq!(rx.try_recv().unwrap()["choice"], "Trust this folder");
}

#[test]
fn folder_review_wraps_path_between_components_without_losing_data() {
    let (tx, _rx) = channel();
    let mut app = App::new(json!({"trusted":false}), tx);
    let path = "/long_parent/more_nested_folders/another_directory/資料/project";
    app.receive(json!({"type":"approval","text":format!("Trust folder {path}?\nFuture sessions use this choice."),"choices":["Trust this folder","deny"],"id":2}));
    for w in 27..=50 {
        let rows = screen(&mut app, w, 12);
        assert!(rows.iter().any(|r| r.contains("project")), "{rows:?}");
        assert!(
            rows.iter()
                .map(|s| s.trim_start())
                .collect::<String>()
                .contains(path)
        );
    }
}

#[test]
fn read_counts_and_confirmation_labels_describe_the_action() {
    let (mut app, _rx) = start();
    for op in ["search_files", "list_files", "read_file"] {
        for _ in 0..2 {
            app.receive(
                json!({"type":"tool","name":op,"outcome":"ok","text":"inspected","target":"same"}),
            );
        }
    }
    let body = screen(&mut app, 80, 30).join("\n");
    for label in ["2 file searches", "2 folder listings", "2 file reads"] {
        assert!(body.contains(label), "{body}");
    }
    app.receive(json!({"type":"approval","id":1,"choices":["once","deny"],"text":"Allow?"}));
    let body = screen(&mut app, 40, 12).join("\n");
    assert!(
        body.contains("ENTER confirm") && body.contains("ESC deny"),
        "{body}"
    );
}

#[test]
fn trust_transition_cannot_accept_an_invisible_draft() {
    let (tx, rx) = channel();
    let mut app = App::new(json!({"trusted":false}), tx);
    app.paste("pending");
    key(&mut app, K::Char('x'));
    key(&mut app, K::Enter);
    assert!(app.draft.text.is_empty() && rx.try_recv().is_err());
}

#[test]
fn resume_pages_count_sessions_instead_of_hit_rows() {
    let choices=(1..=8).map(|i|format!("A session with a long title · #1234567{i} · 2026-01-01 13:55 · Conversation 111 tokens")).collect::<Vec<_>>();
    for w in [40, 55, 80] {
        let mut picker =
            menu::Picker::request(&json!({"type":"picker","text":"Resume","choices":choices}));
        picker.draw(w, 7);
        let last = picker.hit.last().unwrap().1;
        picker.key(KeyEvent::new(K::PageDown, M::NONE));
        assert_eq!(picker.selected, last.max(1), "{w}");
        picker.draw(w, 7);
        picker.key(KeyEvent::new(K::PageUp, M::NONE));
        assert_eq!(picker.selected, 0);
    }
}

#[test]
fn direct_shell_output_is_literal_in_live_and_permanent_rows() {
    let (mut app, _rx) = start();
    enter(&mut app, "!example");
    app.receive(
        json!({"type":"answer","literal":true,"text":"exit 0\nalpha\n  **beta**\n\n# end"}),
    );
    let live = screen(&mut app, 40, 20);
    let saved = app
        .history
        .permanent(40, "12h")
        .iter()
        .map(Row::text)
        .collect::<Vec<_>>();
    for rows in [live, saved] {
        assert!(
            rows.windows(5).any(|w| w[0] == "  ⎿  exit 0"
                && w[1] == "     alpha"
                && w[2] == "       **beta**"
                && w[3].trim().is_empty()
                && w[4] == "     # end"),
            "{rows:?}"
        );
    }
}

#[test]
fn narrow_suggestions_drop_fragments_and_keep_the_same_draft() {
    let (mut app, _rx) = start();
    app.paste("/he");
    for w in [20, 80, 20] {
        let rows = screen(&mut app, w, 15);
        let label = rows
            .iter()
            .find(|s| s.contains("/help"))
            .unwrap()
            .trim_end();
        if w == 20 {
            assert_eq!(label, "❯ /help");
        } else {
            assert!(label.contains("Commands and keyboard shortcuts"));
        }
        assert_eq!(app.draft.text, "/he");
    }
    key(&mut app, K::Esc);
    ctrl(&mut app, 'u');
    app.receive(json!({"type":"status","model":"sample","model_selected":"sample"}));
    let screen = screen(&mut app, 80, 20).join("\n");
    assert!(screen.contains("Selected · sample") && !screen.contains("Saved"));
}

#[test]
fn narrow_resume_keeps_distinguishing_suffix_and_whole_token_units() {
    let choices = ["a1", "b2"].map(|tail| {
        format!(
            "Demo · #{}{tail} · 2026-01-01 13:55 · Conversation 214 tokens",
            "0".repeat(30)
        )
    });
    let mut picker =
        menu::Picker::request(&json!({"type":"picker","text":"Resume","choices":choices}));
    let labels = picker
        .draw(25, 12)
        .iter()
        .map(Row::text)
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        labels.contains("a1") && labels.contains("b2") && labels.contains("214 tokens"),
        "{labels}"
    );
}

#[test]
fn switching_to_ask_without_folder_access_keeps_chat_visible_but_disables_files() {
    let (tx, _rx) = channel();
    let mut app = App::new(json!({"trusted":true,"mode":"yolofr","folder":"demo"}), tx);
    app.tasks.files.push("example_file".into());
    key(&mut app, K::BackTab);
    app.receive(json!({"type":"status","mode":"ask","trusted":false}));
    app.paste("draft @example_");
    let body = screen(&mut app, 80, 24).join("\n");
    assert!(
        body.contains("Ask") && body.contains("❯ draft @example_"),
        "{body:?}"
    );
    assert!(app.suggestions.is_empty());
}

#[test]
fn leaving_automatic_mode_suspends_cached_files_until_access_is_confirmed() {
    let (tx, _rx) = channel();
    let mut app = App::new(json!({"trusted":true,"mode":"yolofr","folder":"demo"}), tx);
    app.tasks.files.push("example_file".into());
    app.paste("@example_");
    assert_eq!(app.suggestions.len(), 1);
    key(&mut app, K::BackTab);
    key(&mut app, K::Tab);
    assert_eq!(app.draft.text, "@example_");
    app.local(platform::Local::Files(
        "demo".into(),
        vec!["example_file".into()],
    ));
    assert!(app.suggestions.is_empty());
    app.receive(json!({"type":"status","mode":"ask","trusted":true}));
    key(&mut app, K::Tab);
    assert_eq!(app.draft.text, "@example_file ");
}

#[test]
fn resize_keeps_live_frames_off_the_shell_and_restores_before_replay() {
    let (mut app, _rx) = start();
    app.history.push(Role::Reply, "UNIQUEFIRST");
    app.history.push(Role::Reply, "UNIQUESECOND");
    let mut screen = Screen {
        anchor: true,
        enhanced: true,
        palette: Palette::Indexed,
        color: false,
        kitty: false,
    };
    let mut output = Vec::new();
    screen.start(&mut output, 30).unwrap();
    let mut previous = None;
    for (w, h) in [(100, 30), (48, 12), (94, 24), (40, 8), (100, 30)] {
        let frame = app.frame(w, h);
        screen
            .paint(&mut output, previous.as_ref(), &frame)
            .unwrap();
        previous = Some(frame);
    }
    screen.leave(&mut output, 30).unwrap();
    screen.transcript(&mut output, &mut app, 100).unwrap();
    let bytes = String::from_utf8(output).unwrap();
    let (before, live) = bytes
        .split_once("\x1b[?1049h")
        .expect("isolate live rows before the first frame");
    assert!(!before.contains('\n'));
    let (live, after) = live.split_once("\x1b[?1049l").expect("restore shell");
    assert!(live.contains("UNIQUEFIRST") && live.contains("UNIQUESECOND"));
    assert!(!after.contains("?1049") && !live.contains("?1049"));
    assert!(
        !live.contains("?2004l") && !after.contains("?2004l"),
        "keep paste framed while replaying"
    );
    assert_eq!(after.matches("UNIQUEFIRST").count(), 1);
    assert_eq!(after.matches("UNIQUESECOND").count(), 1);
    assert!(!bytes.contains("\x1b[3J"));
}

#[test]
fn tmux_tracks_a_drag_past_the_original_pty_notification() {
    let first = Instant::now();
    let mut pane = TmuxPane {
        enabled: true,
        last_resize: Some(first),
    };
    let later = first + Duration::from_millis(240);
    assert!(pane.tracking_at(later));
    pane.observed(later, (40, 12), (42, 12));
    assert!(pane.tracking_at(first + Duration::from_millis(360)));
    pane.observed(first + Duration::from_millis(400), (42, 12), (42, 12));
    assert!(!pane.tracking_at(first + Duration::from_millis(600)));
}

#[test]
fn queued_input_crossing_a_resize_cannot_confirm_a_different_review() {
    let enter = Event::Key(KeyEvent::new(K::Enter, M::NONE));
    let escape = Event::Key(KeyEvent::new(K::Esc, M::NONE));
    let paste = Event::Paste("yes\r".into());
    let select = Event::Key(KeyEvent::new(K::Char('y'), M::NONE));
    let mut pending = VecDeque::from([select.clone()]);
    let mut queued = [
        Event::Resize(80, 24),
        enter.clone(),
        paste.clone(),
        escape.clone(),
    ]
    .into_iter();
    assert!(collect_input(&mut pending, false, true, || Ok(queued.next())).unwrap());
    assert_eq!(pending, [select, paste, escape]);
    let mut typed = [enter.clone()].into_iter();
    assert!(!collect_input(&mut pending, true, true, || Ok(typed.next())).unwrap());
    assert!(pending.is_empty());
    let mut draft = [enter.clone()].into_iter();
    assert!(!collect_input(&mut pending, false, false, || Ok(draft.next())).unwrap());
    assert_eq!(pending, [enter]);
}

#[test]
fn settings_keep_the_banner_rule_and_separate_the_tabs() {
    let (mut app, _rx) = start();
    enter(&mut app, "/config");
    for _ in 0..3 {
        let rows = screen(&mut app, 90, 32);
        assert_eq!(rows[3], "▁".repeat(90));
        let tab = rows
            .iter()
            .position(|s| s.contains("Config") && s.contains("Usage"))
            .unwrap();
        assert!(rows[tab + 1].is_empty());
        key(&mut app, K::Right);
    }
}

#[test]
fn help_continuations_align_with_the_description() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"status","slash_commands":[["/demo","A description that continues over several lines and ends here."]]}));
    enter(&mut app, "/help");
    let rows = app
        .history
        .permanent(42, "12h")
        .iter()
        .map(|r| r.text())
        .collect::<Vec<_>>();
    let i = rows
        .iter()
        .position(|line| line.starts_with("/demo"))
        .unwrap();
    assert_eq!(
        rows[i + 1].len() - rows[i + 1].trim_start().len(),
        16,
        "{rows:?}"
    );
}

#[test]
fn reports_wrap_long_paths_beneath_their_labels() {
    let report = "Server:  https://example.invalid/an/especially/long/path\nFAIL Silero VAD cache (資料/voice)  -> run jarvis wake test";
    let wrapped = command_output(report, 32);
    assert!(wrapped.lines().all(|s| cells(s) <= 32));
    assert!(wrapped.lines().nth(1).unwrap().starts_with("         "));
    assert!(wrapped.contains("\n     -> run jarvis wake test"));
}

#[test]
fn a_steer_and_a_tool_precede_the_final_streamed_reply() {
    let (mut app, _rx) = start();
    enter(&mut app, "hello");
    app.receive(json!({"type":"delta","text":"Reading first."}));
    app.receive(json!({"type":"tool","text":"Read sample"}));
    app.receive(json!({"type":"accepted","text":"direction"}));
    app.receive(json!({"type":"delta","text":"Done now."}));
    app.receive(json!({"type":"answer","text":"Final words"}));
    let rows = app.history.plain("12h").collect::<Vec<_>>().join("\n");
    assert!(rows.find("Final words").unwrap() > rows.find("direction").unwrap());
}

#[test]
fn midstream_notice_preserves_partial_and_offers_both_compaction_actions() {
    let (mut app, _rx) = start();
    enter(&mut app, "hello");
    app.receive(json!({"type":"delta","accepted":true,"text":"Alpha"}));
    app.receive(json!({"type":"notice","text":"important"}));
    app.receive(json!({"type":"delta","accepted":true,"text":"Beta"}));
    let rows = app.history.plain("12h").collect::<Vec<_>>().join("\n");
    assert!(rows.contains("AlphaBeta"), "{rows}");
    app.draft.insert("/compact");
    assert!(
        app.follow_label().contains("queue")
            && app.follow_label().contains("interrupt and compact")
    );
    assert!(app.busy.is_some());
}

#[test]
fn only_accepted_prefixes_reach_live_frames_and_interruptions() {
    let (mut app, _rx) = start();
    enter(&mut app, "check");
    for event in [
        json!({"type":"delta","text":"MARKER"}),
        json!({"type":"progress","phase":"checking","text":"MARKER"}),
        json!({"type":"tool_start","name":"read_file","path":"MARKER"}),
        json!({"type":"tool","name":"read_file","outcome":"ok","text":"Read notes"}),
        json!({"type":"delta","accepted":true,"text":"Kept"}),
        json!({"type":"answer","cancelled":true}),
    ] {
        app.receive(event);
        for width in [36, 110] {
            let body = screen(&mut app, width, 18).join("\n");
            assert!(!body.contains("MARKER"), "{body}");
        }
    }
    let body = app.history.plain("12h").collect::<Vec<_>>().join("\n");
    assert_eq!(body.matches("Kept").count(), 1);
    assert!(body.contains("Interrupted") && !body.contains("MARKER"));
}

#[test]
fn activity_is_docked_and_receipt_is_folded() {
    let (mut app, _rx) = start();
    enter(&mut app, "review");
    for _ in 0..3 {
        app.receive(json!({"type":"tool","name":"read_file","text":"Read notes","outcome":"ok"}));
    }
    app.receive(json!({"type":"progress","phase":"compacting"}));
    let rows = screen(&mut app, 80, 22);
    assert!(
        rows[16].contains("Compacting") && rows[16].contains("3 calls"),
        "{rows:?}"
    );
    app.receive(json!({"type":"compacted","summary":"Keep UTC"}));
    app.receive(json!({"type":"status","busy":false}));
    let body = screen(&mut app, 80, 22).join("\n");
    assert!(body.contains("✻ Conversation compacted (ctrl+o to see full summary)"));
    assert!(!body.contains("Keep UTC"));
    ctrl(&mut app, 'o');
    assert!(screen(&mut app, 80, 22).join("\n").contains("Keep UTC"));
}
#[test]
fn busy_commands_and_duplicate_messages_keep_their_ids_and_draft() {
    let (mut app, rx) = start();
    enter(&mut app, "review");
    rx.try_iter().for_each(drop);
    app.paste("/com");
    assert!(app.suggestions.iter().any(|s| s.0 == "/compact"));
    assert!(!app.follow_label().contains("Unknown"));
    key(&mut app, K::Tab);
    enter(&mut app, "dates");
    let compact = rx.try_recv().unwrap();
    assert_eq!(compact["kind"], "compact");
    assert_eq!(compact["text"], "/compact dates");
    for _ in 0..2 {
        app.paste("same");
        ctrl(&mut app, 'q');
    }
    let a = rx.try_recv().unwrap();
    let b = rx.try_recv().unwrap();
    assert_ne!(a["id"], b["id"]);
    app.paste("draft");
    // Both messages come back by their own IDs. The command keeps waiting.
    key(&mut app, K::Up);
    for sent in [&a, &b] {
        assert_eq!(
            rx.try_recv().unwrap(),
            json!({"type":"recall","id":sent["id"],"session_id":"fixture"})
        );
    }
    assert_eq!(app.draft.text, "same\nsame\ndraft");
    assert!(
        screen(&mut app, 80, 24)
            .join("\n")
            .contains("❯ /compact dates")
    );
    app.draft = Draft::default();
    app.receive(json!({"type":"pending","session_id":"fixture","items":[b,compact]}));
    modified(&mut app, K::Enter, M::CONTROL);
    assert_eq!(
        rx.try_recv().unwrap(),
        json!({"type":"send_now","id":b["id"],"session_id":"fixture"})
    );
    assert!(rx.try_recv().is_err());
}
#[test]
fn compact_now_and_background_stop_are_individually_bound() {
    let (mut app, rx) = start();
    enter(&mut app, "review");
    rx.try_iter().for_each(drop);
    app.paste("/compact dates");
    modified(&mut app, K::Enter, M::CONTROL);
    let now = rx.try_recv().unwrap();
    assert_eq!(now["type"], "interrupt_compact");
    assert_eq!(now["text"], "/compact dates");
    for id in ["first", "second"] {
        app.receive(json!({"type":"job","session_id":"fixture","id":id,"state":"running","name":"Export check"}));
    }
    app.receive(json!({"type":"pending","session_id":"fixture","items":[]}));
    app.receive(json!({"type":"status","busy":false}));
    app.receive(
        json!({"type":"job","session_id":"other","id":"bad","state":"running","name":"MARKER"}),
    );
    let body = screen(&mut app, 46, 16).join("\n");
    assert!(
        !body.contains("MARKER") && body.contains("Export check"),
        "{body}"
    );
    ctrl(&mut app, 'p');
    key(&mut app, K::Down);
    key(&mut app, K::Delete);
    assert_eq!(
        rx.try_recv().unwrap(),
        json!({"type":"job_stop","id":"second","session_id":"fixture"})
    );
    app.receive(json!({"type":"job","session_id":"fixture","id":"second","state":"unverified","name":"Export check"}));
    assert!(screen(&mut app, 80, 22).join("\n").contains("unverified"));
}

#[test]
fn stale_queue_envelopes_cannot_clear_the_current_session() {
    let (mut app, _rx) = start();
    enter(&mut app, "review");
    app.paste("current item");
    ctrl(&mut app, 'q');
    for items in [
        json!([]),
        json!([{"id":"foreign","session_id":"other","text":"MARKER"}]),
    ] {
        app.receive(json!({"type":"pending","session_id":"other","items":items}));
        let body = screen(&mut app, 60, 16).join("\n");
        assert!(
            body.contains("current item") && !body.contains("MARKER"),
            "{body}"
        );
    }
}

#[test]
fn estimated_progress_counts_once_and_adds_up_over_the_whole_request() {
    let (mut app, _rx) = start();
    enter(&mut app, "review");
    for n in [13, 37, 37] {
        app.receive(json!({"type":"progress","phase":"generating","estimated_tokens":n}));
        assert!(
            screen(&mut app, 60, 16)
                .join("\n")
                .contains(&format!("{n} tokens"))
        );
    }
    app.receive(json!({"type":"delta","accepted":true,"text":"Checked"}));
    let body = screen(&mut app, 60, 16).join("\n");
    assert_eq!(body.matches("tokens").count(), 1);
    assert!(body.contains("37 tokens"));
    assert!(!body.contains('~'), "{body}");
    app.receive(json!({"type":"progress","phase":"generating"}));
    assert!(screen(&mut app, 60, 16).join("\n").contains("37 tokens"));
    app.receive(json!({"type":"progress","phase":"generating","estimated_tokens":5}));
    assert!(screen(&mut app, 60, 16).join("\n").contains("42 tokens"));
}

#[test]
fn clarification_is_explicit_and_custom_input_wins() {
    let (mut app, rx) = start();
    enter(&mut app, "Make a loop");
    rx.try_iter().for_each(drop);
    app.receive(
        json!({"type":"answer","text":"Which motion?\n1. Nod (Recommended)\n2. Wave\n3. Blink"}),
    );
    let rows = screen(&mut app, 65, 20).join("\n");
    assert!(rows.contains("Describe"), "{rows}");
    assert!(rows.contains("(Recommended)"));
    assert!(rx.try_recv().is_err());
    app.paste("Tilt");
    key(&mut app, K::Enter);
    assert_eq!(rx.try_recv().unwrap()["text"], "Tilt");
}

#[test]
fn a_choice_never_runs_as_a_command() {
    for choice in ["!touch made", "/clear"] {
        let (mut app, rx) = start();
        enter(&mut app, "Tidy up");
        rx.try_iter().for_each(drop);
        app.receive(json!({"type":"answer","text":format!("How?\n1. {choice} (Recommended)\n2. Wave\n3. Blink")}));
        key(&mut app, K::Enter);
        let sent = rx.try_recv().unwrap();
        assert_eq!(sent["text"], format!("How? My answer: {choice}"));
    }
}

#[test]
fn grouped_clarification_preserves_order_and_waits_for_the_last_answer() {
    let (mut app, rx) = start();
    enter(&mut app, "Make a loop");
    rx.try_iter().for_each(drop);
    app.receive(json!({"type":"answer","text":"Which motion?\n1. Nod (Recommended)\n2. Wave\n3. Blink\n\nHow fast?\n1. Slow (Recommended)\n2. Medium\n3. Fast"}));
    key(&mut app, K::Enter);
    assert!(rx.try_recv().is_err());
    key(&mut app, K::Down);
    key(&mut app, K::Enter);
    assert_eq!(
        rx.try_recv().unwrap()["text"],
        "Which motion? My answer: Nod\nHow fast? My answer: Medium"
    );
    assert!(
        menu::Picker::clarification("Which motion?\n\n1. Nod (Recommended)\n2. Wave\n3. Blink")
            .is_some()
    );
    let shared: Value =
        serde_json::from_str(include_str!("../../../contracts/cases/questions.json")).unwrap();
    for case in shared.as_array().unwrap() {
        let expected = case["questions"].as_array().unwrap();
        let picker = menu::Picker::clarification(case["reply"].as_str().unwrap());
        assert_eq!(picker.is_some(), !expected.is_empty(), "{case}");
        let Some(mut picker) = picker else { continue };
        for question in expected {
            assert_eq!(picker.title, question[0]);
            let (_own_answer, given) = picker.choices.split_last().unwrap();
            assert_eq!(json!(given), question[1]);
            picker.advance("Yes".into());
        }
    }
    // A question can follow a report. The report stays in the chat.
    for report in [
        "The board works.\n\nThe sound is open. Is it loud?\n\n",
        "The board works:\n",
        "- Board done\n- Score done\n\n",
    ] {
        let reply =
            format!("{report}Which sound?\n1. Soft clicks (Recommended)\n2. Chimes\n3. None");
        let picker = menu::Picker::clarification(&reply).expect(&reply);
        assert_eq!(picker.title, "Which sound?");
        assert!(jarvis_engine::asks(&reply));
    }
    for text in [
        "No question",
        "Three steps.\n\n1. Open it\n2. Play\n3. Stop",
        "Which one?\n1. One (Recommended)\n2. Two\n3. Three\n\nTell me and I will start.",
        "Which?\n1. One (Recommended)\n2. Two",
        "/clear?\n1. One (Recommended)\n2. Two\n3. Three",
    ] {
        assert!(menu::Picker::clarification(text).is_none());
    }
}

fn text(rows: &[String]) -> String {
    rows.iter()
        .map(|s| s.trim_end())
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn a_dropped_connection_counts_down_to_the_next_try() {
    let (mut app, _rx) = start();
    app.receive(
        json!({"type":"progress","phase":"retrying","reason":"Connection dropped",
        "attempt":5,"limit":10,"wait_ms":8000}),
    );
    let frame = app.frame(80, 30);
    let row = frame.rows.iter().find(|r| r.text().contains("dropped"));
    let row = row.unwrap();
    assert!(
        row.text()
            .ends_with(" Connection dropped · retrying in 8s · attempt 5/10"),
        "{}",
        row.text()
    );
    assert_eq!(row.spans.first().unwrap().ink, Ink::Error);
    assert_eq!(row.spans.last().unwrap().ink, Ink::Muted);
    // The next try shows as ordinary work, and so does a stop.
    app.receive(json!({"type":"progress","phase":"generating"}));
    assert!(!text(&screen(&mut app, 80, 30)).contains("retrying"));
}

#[test]
fn an_error_is_an_ordinary_line_in_red() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"message","text":"- one\n- two"}));
    app.receive(json!({"type":"error","text":"Jarvis cannot be reached."}));
    let frame = app.frame(80, 30);
    let at = |start: &str| {
        let row = frame.rows.iter().find(|r| r.text().starts_with(start));
        row.unwrap_or_else(|| panic!("{start}")).clone()
    };
    let error = at("● Error: Jarvis cannot be reached.");
    assert!(error.spans.iter().all(|s| s.ink == Ink::Error), "{error:?}");
    let list = at("  - two");
    let marker = list.spans.iter().find(|s| s.text.contains('-')).unwrap();
    assert_eq!(marker.ink, Ink::Plain);
}

#[test]
fn a_tool_call_shows_its_argument_and_a_folded_result() {
    let (mut app, _rx) = start();
    let rows: Vec<_> = (1..=14)
        .map(|n| json!([n, " ", format!("line {n}")]))
        .collect();
    app.receive(json!({"type":"message","text":"I will write the file."}));
    app.receive(json!({"type":"tool","name":"write_file","outcome":"ok","label":"Write","input":"src/a.ts","summary":"Wrote 14 lines to src/a.ts","rows":rows,"fold":10,"detail":"raw"}));
    app.receive(json!({"type":"tool","name":"run_command","outcome":"failed","label":"Bash","input":"bun test","summary":"Error: Exit code 1","rows":[[null," ","boom"]],"fold":3,"detail":"raw"}));
    let body = text(&screen(&mut app, 80, 40));
    assert!(
        body.contains(
            "● I will write the file.\n\n● Write(src/a.ts)\n  ⎿  Wrote 14 lines to src/a.ts\n       1 line 1\n"
        ),
        "{body}"
    );
    assert!(
        body.contains("      10 line 10\n     … +4 lines (ctrl+o to expand)\n\n● Bash(bun test)\n  ⎿  Error: Exit code 1\n     boom"),
        "{body}"
    );
    assert!(!body.contains("line 11") && !body.contains("raw"), "{body}");
    ctrl(&mut app, 'o');
    let body = text(&screen(&mut app, 80, 40));
    assert!(
        body.contains("line 14") && !body.contains("ctrl+o"),
        "{body}"
    );
    for w in 1..60 {
        screen(&mut app, w, 24);
    }
}

#[test]
fn an_edit_shows_added_and_removed_lines_in_their_colours() {
    let (mut app, _rx) = start();
    app.receive(json!({"type":"tool","name":"write_file","outcome":"ok","label":"Update","input":"a","summary":"Added 1 line, removed 1 line","rows":[[9," ","same"],[10,"-","old"],[10,"+","new"]],"fold":10}));
    let frame = app.frame(60, 24);
    let row = |needle: &str| {
        let mut rows = frame.rows.iter();
        rows.find(|r| r.text().contains(needle)).unwrap()
    };
    // As in Claude Code: the sign has the colour, the line a backdrop, and the code stays readable.
    for (needle, added, ink) in [("10 -old", false, Ink::Error), ("10 +new", true, Ink::Good)] {
        let row = row(needle);
        assert_eq!(row.tint.as_ref().unwrap().added, added);
        assert!(
            row.spans
                .iter()
                .any(|s| s.text.contains("10") && s.ink == ink)
        );
        assert_eq!(row.spans.last().unwrap().ink, Ink::Plain);
    }
    assert!(row(" 9  same").tint.is_none());
}

#[test]
fn a_changed_line_has_a_backdrop_to_the_edge_and_marks_the_words_that_differ() {
    let (mut app, _rx) = start();
    let rows = json!([
        [4, "-", "let total = count(rows, 1);"],
        [4, "+", "let total = count(rows, 20);"],
        [null, "…", ""],
        [9, "-", "entirely other words here"],
        [9, "+", "fn main() {}"]
    ]);
    app.receive(json!({"type":"tool","name":"write_file","outcome":"ok","label":"Update","input":"src/a.rs","summary":"Added 2 lines, removed 2 lines","rows":rows,"fold":5}));
    let frame = app.frame(60, 30);
    let line = |needle: &str, palette| {
        let mut rows = frame.rows.iter();
        let row = rows.find(|r| r.text().contains(needle)).unwrap();
        let mut bytes = vec![];
        draw(&mut bytes, row, true, palette, true).unwrap();
        String::from_utf8(bytes).unwrap()
    };
    let old = line("4 -let", Palette::TrueColor);
    assert!(
        !old.starts_with("\x1b[0m\x1b[48"),
        "the branch has no backdrop: {old:?}"
    );
    assert!(
        old.contains("48;2;58;40;54") && old.ends_with("\x1b[K\x1b[0m"),
        "{old:?}"
    );
    // Only the number differs. What is gone has no code colours, and what is new keeps them.
    assert!(old.contains("48;2;95;56;72m1"), "{old:?}");
    assert!(!old.contains("1;35m"), "{old:?}");
    let new = line("4 +let", Palette::TrueColor);
    assert!(new.contains("\x1b[48;2;51;87;81m\x1b[33m20"), "{new:?}");
    assert!(new.contains("\x1b[48;2;37;55;58m\x1b[1;35mlet"), "{new:?}");
    // A line that is mostly new is one colour.
    assert!(!line("9 -entirely", Palette::TrueColor).contains("95;56;72"));
    assert!(line("9 +fn main", Palette::Indexed).contains("48;5;22"));
    // Sixteen colours have no quiet backdrop.
    assert!(!line("9 +fn main", Palette::Ansi).contains("[4"));
    assert!(frame.rows.iter().any(|r| r.text().trim() == "…"));
}

#[test]
fn the_task_list_stays_with_the_progress_line() {
    let (mut app, _rx) = start();
    enter(&mut app, "build it");
    let entries = |last: &str| json!({"type":"plan","entries":[{"content":"First job","status":"completed"},{"content":"Second job","status":"in_progress"},{"content":"Third job","status":last}]});
    app.receive(entries("pending"));
    app.receive(json!({"type":"tool","name":"todo_write","outcome":"ok","label":"Todo write"}));
    let body = text(&screen(&mut app, 80, 30));
    assert!(
        body.contains("Second job… (")
            && body.contains("  ⎿  ✓ First job\n     ■ Second job\n     □ Third job"),
        "{body}"
    );
    assert!(!body.contains("Todo write"), "{body}");
    app.receive(json!({"type":"answer","text":"Stopped early."}));
    let body = text(&screen(&mut app, 80, 30));
    assert!(
        body.contains("● Tasks(1 of 3 done)\n  ⎿  ✓ First job")
            && body.find("□ Third job") < body.find("● Stopped early.")
            && !body.contains("job… ("),
        "{body}"
    );
    // The next request works on with the same list until it is replaced or finished.
    enter(&mut app, "again");
    let body = text(&screen(&mut app, 80, 30));
    assert!(
        body.contains("Second job… (") && body.matches("Third job").count() == 2,
        "{body}"
    );
    app.receive(json!({"type":"plan","entries":[{"content":"Only job","status":"completed"}]}));
    app.receive(json!({"type":"answer","text":"Finished."}));
    let body = text(&screen(&mut app, 80, 40));
    assert!(
        body.contains("● Tasks\n  ⎿  ✓ Only job\n\n● Finished."),
        "{body}"
    );
}

#[test]
fn headings_have_no_marks_and_lists_end_with_a_blank_line() {
    let rows = markdown("## Done\n\nAll of it:\n- one\n- two\n\nNext:\n1. three\n\nBye").wrap(
        40,
        "",
        Ink::Plain,
    );
    let lines: Vec<_> = rows.iter().map(Row::text).collect();
    assert_eq!(
        lines,
        [
            "Done",
            "",
            "All of it:",
            "- one",
            "- two",
            "",
            "Next:",
            "1. three",
            "",
            "Bye"
        ]
    );
}

#[test]
fn a_long_command_is_folded_until_opened() {
    let (mut app, _rx) = start();
    let script = "cd app && bun -e '\nconst one = 1;\nconst two = 2;\nserve(one, two);'";
    app.receive(json!({"type":"tool","name":"run_command","outcome":"ok","label":"Bash","input":script,"summary":"(No output)","detail":"exit 0"}));
    let body = text(&screen(&mut app, 80, 30));
    assert!(
        body.contains("const one = 1;…)") && !body.contains("two"),
        "{body}"
    );
    ctrl(&mut app, 'o');
    assert!(text(&screen(&mut app, 80, 30)).contains("serve(one, two);')"));
}

#[test]
fn an_unfinished_task_list_comes_and_goes_with_its_conversation() {
    let (mut app, _rx) = start();
    let saved = json!([{"content":"Saved job","status":"in_progress"}]);
    app.receive(json!({"type":"status","session_id":"old","history":[],"plan":saved}));
    // Nothing is pinned while no work runs. The next request works on with the list.
    assert!(!text(&screen(&mut app, 80, 30)).contains("Saved job"));
    enter(&mut app, "go on");
    assert!(text(&screen(&mut app, 80, 30)).contains("■ Saved job"));
    app.receive(json!({"type":"answer","text":"Paused."}));
    app.receive(json!({"type":"status","session_id":"new","history":[],"plan":[]}));
    enter(&mut app, "hello");
    assert!(!text(&screen(&mut app, 80, 30)).contains("Saved job"));
}

#[test]
fn the_menu_and_the_progress_line_do_not_touch_the_transcript() {
    let (mut app, _rx) = start();
    enter(&mut app, "hello");
    for _ in 0..30 {
        app.receive(json!({"type":"tool","name":"run_command","outcome":"ok","label":"Bash","input":"ls","summary":"(No output)"}));
    }
    app.paste("/");
    let rows = screen(&mut app, 80, 30);
    let progress = rows.iter().position(|r| r.contains("… (")).unwrap();
    let menu = rows.iter().position(|r| r.contains("/help")).unwrap();
    assert!(rows[progress - 1].trim().is_empty(), "{rows:?}");
    assert!(rows[menu - 1].trim().is_empty(), "{rows:?}");
}

#[test]
fn removed_commands_are_unknown_and_not_offered() {
    let (mut app, _rx) = start();
    enter(&mut app, "/help");
    let help = app
        .history
        .permanent(100, "12h")
        .iter()
        .map(Row::text)
        .collect::<Vec<_>>()
        .join("\n");
    for name in [
        "/trust",
        "/steps",
        "/sources",
        "/recovery",
        "/followups",
        "/time-format",
    ] {
        assert!(!help.contains(name), "{name}");
    }
}

#[test]
fn scrolling_up_line_by_line_passes_blank_lines() {
    let mut history = History::default();
    for n in 0..20 {
        history.push(Role::Reply, &format!("reply {n}"));
    }
    history.page(40, 10, "24h");
    let mut top = String::new();
    for _ in 0..40 {
        history.scroll(-1);
        top = history.page(40, 10, "24h").rows[0].text();
    }
    assert_eq!(top, "● reply 0");
}

#[test]
fn a_waited_for_command_shows_its_newest_line_and_ctrl_b_lets_it_go_on() {
    let (mut app, sent) = start();
    ctrl(&mut app, 'b');
    assert!(sent.try_recv().is_err(), "nothing runs");
    app.receive(json!({"type":"status","busy":true}));
    app.receive(json!({"type":"progress","phase":"tool","name":"run_command"}));
    app.receive(
        json!({"type":"progress","phase":"tool","name":"run_command","line":"12 of 40 done"}),
    );
    let shown = screen(&mut app, 90, 16).join("\n");
    assert!(shown.contains("⎿  12 of 40 done"), "{shown}");
    assert!(!shown.contains("Ctrl+B"), "{shown}");
    let long_ago = Instant::now().checked_sub(Duration::from_secs(6)).unwrap();
    app.busy.as_mut().unwrap().command.as_mut().unwrap().0 = long_ago;
    let shown = screen(&mut app, 90, 16).join("\n");
    assert!(
        shown.contains("12 of 40 done · Ctrl+B to go on in the background"),
        "{shown}"
    );
    ctrl(&mut app, 'b');
    assert_eq!(sent.try_recv().unwrap(), json!({"type":"hand_off"}));
    app.receive(json!({"type":"tool","name":"run_command","outcome":"ok"}));
    assert!(!screen(&mut app, 90, 16).join("\n").contains("⎿  12 of 40"));
}

#[test]
fn a_turn_that_began_by_itself_is_a_notice_in_an_opened_chat() {
    let (tx, _sent) = channel();
    let history = json!([{"role":"notice","content":"Background command b1 ended"},{"role":"assistant","content":"It is done."}]);
    let mut app = App::new(json!({"session_id":"fixture","history":history}), tx);
    let shown = screen(&mut app, 80, 16).join("\n");
    assert!(shown.contains("Background command b1 ended"), "{shown}");
    assert!(!shown.contains("❯ Background"), "{shown}");
}

/// Types its lines one by one, each when it is let go.
struct Typist(Receiver<&'static str>);
impl std::io::Read for Typist {
    fn read(&mut self, into: &mut [u8]) -> std::io::Result<usize> {
        let line = self.0.recv().unwrap_or_default();
        into[..line.len()].copy_from_slice(line.as_bytes());
        Ok(line.len())
    }
}

#[test]
fn the_line_based_chat_shows_a_turn_that_begins_by_itself() {
    let (tx, output) = channel();
    let (input, rx) = channel();
    let (typing, typed) = channel();
    let jarvis = std::thread::spawn(move || {
        let next = |kind: &str| loop {
            let event: Value = output.recv().unwrap();
            if event["type"] == kind {
                return event;
            }
        };
        typing.send("Build it\n").unwrap();
        next("submit");
        for msg in [
            json!({"type":"job","session_id":"fixture","id":"b1","name":"make all","state":"running"}),
            json!({"type":"answer","text":"It runs."}),
            json!({"type":"status","busy":false}),
            json!({"type":"job","session_id":"fixture","id":"b1","name":"make all","state":"completed"}),
            json!({"type":"notice","text":"Background command b1 ended"}),
            json!({"type":"status","busy":true}),
            json!({"type":"approval","id":"a","text":"Install it?","choices":["once","deny"]}),
        ] {
            input.send(msg).unwrap();
        }
        // The line that the prompt waits for answers the question.
        std::thread::sleep(std::time::Duration::from_millis(600));
        typing.send("1\n").unwrap();
        assert_eq!(next("approval")["choice"], "once");
        for msg in [
            json!({"type":"answer","text":"It is built."}),
            json!({"type":"status","busy":false}),
        ] {
            input.send(msg).unwrap();
        }
        std::thread::sleep(std::time::Duration::from_millis(600));
        typing.send("Thanks\n").unwrap();
        assert_eq!(next("submit")["text"], "Thanks");
        input
            .send(json!({"type":"answer","text":"Glad to help."}))
            .unwrap();
        typing.send("/exit\n").unwrap();
        next("exit");
    });
    let mut out = vec![];
    let reader = std::io::BufReader::new(Typist(typed));
    let initial = json!({"session_id":"fixture"});
    plain::run(initial, tx, rx, reader, &mut out, true).unwrap();
    jarvis.join().unwrap();
    let out = String::from_utf8(out).unwrap();
    let parts = [
        "Jarvis > It runs.",
        "Background > make all · completed",
        "Background command b1 ended",
        "Install it?",
        "Jarvis > It is built.",
        "You > ",
        "Jarvis > Glad to help.",
    ];
    let mut rest = out.as_str();
    for part in parts {
        let (_, after) = rest
            .split_once(part)
            .unwrap_or_else(|| panic!("{part}: {out}"));
        rest = after;
    }
}
