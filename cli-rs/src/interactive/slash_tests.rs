#[path = "../../tests/support/gateway.rs"]
mod gateway;
use super::*;
use std::{fs, time::Duration};

struct Chat {
    rt: Runtime,
    ui: Terminal,
    events: Receiver<Value>,
    tmp: tempfile::TempDir,
}

impl Chat {
    fn new() -> Result<Self> {
        Self::with_server("http://127.0.0.1:1")
    }

    fn with_server(server: &str) -> Result<Self> {
        let tmp = tempfile::tempdir()?;
        let folder = tmp.path().join("project");
        fs::create_dir(&folder)?;
        let folder = storage::canonical(&folder)?;
        let p = Profile {
            state: tmp.path().join("state"),
            config: tmp.path().join("config"),
            cache: tmp.path().join("cache"),
            settings: Default::default(),
        };
        crate::profile::atomic(
            &p.state.join("tester-auth.json"),
            json!({
                "server":server,"access_token":"fixture","refresh_token":"test",
                "expires_at":9000000000.0,"login_id":"fixed"
            })
            .to_string()
            .as_bytes(),
        )?;
        jarvis_local::trust(&folder, &p.state).unwrap();
        let conv = Conversation::terminal(&p, &folder, "low", None)?;
        let rt = Runtime::open(p, folder, "interactive", "ask", "low", conv)?;
        let (tx, events) = mpsc::channel();
        let ui = Terminal {
            tx,
            rx: mpsc::channel().1,
            cancel: Arc::new(AtomicBool::new(false)),
            pending: Default::default(),
            stopping: false,
            live: Arc::new(Mutex::new(LiveSnapshot::default())),
            #[cfg(feature = "voice")]
            voice: crate::audio::Voice::new(false, mpsc::channel().0),
        };
        Ok(Self {
            rt,
            ui,
            events,
            tmp,
        })
    }

    fn command(&mut self, line: &str) -> Result<Value> {
        slash(&mut self.rt, &mut self.ui, line)?;
        Ok(self.events.try_recv()?)
    }

    fn notice(&mut self, line: &str) -> Result<String> {
        let event = self.command(line)?;
        assert_eq!(event["type"], "notice");
        Ok(field(&event, "text").to_owned())
    }

    fn pick(&mut self, line: &str, choices: &[&str], answer: &str) -> Result<Value> {
        let (input, rx) = mpsc::channel();
        self.ui.rx = rx;
        let events = &mut self.events;
        thread::scope(|scope| {
            scope.spawn(move || {
                let picker = events.recv_timeout(Duration::from_secs(5)).unwrap();
                assert_eq!(picker["type"], "picker");
                assert_eq!(picker["choices"], json!(choices));
                input
                    .send(json!({"type":"choice", "id":picker["id"], "choice":answer}))
                    .unwrap();
            });
            slash(&mut self.rt, &mut self.ui, line)
        })?;
        Ok(self.events.try_recv()?)
    }

    fn reload(&self) -> Result<Profile> {
        let mut p = self.rt.p.clone();
        p.settings = fs::read_to_string(p.config.join("config.toml"))?.parse()?;
        Ok(p)
    }
}

#[test]
fn clear_starts_fresh_and_preserves_saved_history() -> Result<()> {
    let mut chat = Chat::new()?;
    let rt = &mut chat.rt;
    rt.conv
        .append("Earlier question", "Earlier answer", vec![], "", "");
    rt.conv.data["summary"] = json!("Earlier summary");
    rt.conv.save(&rt.p)?;
    let old = rt.conv.sid.clone();
    let saved = rt.conv.history();
    assert!(!saved.is_empty());
    let other = chat.tmp.path().join("other");
    fs::create_dir(&other)?;
    let other = storage::canonical(&other)?;
    let read = |local: &mut jarvis_local::Local, name: &str, answer: &str| {
        let file = other.join(name);
        fs::write(&file, name).unwrap();
        local.execute(
            "read_file",
            &json!({"path":file}),
            &[],
            &AtomicBool::new(false),
            &mut |p| {
                assert_eq!(p["kind"], "path");
                answer.into()
            },
        )
    };
    assert_eq!(read(&mut rt.local, "first", "session")["text"], "first");
    assert_eq!(read(&mut rt.local, "second", "deny")["text"], "second");
    rt.sources.push("Earlier snapshot".into());
    slash(rt, &mut chat.ui, "/clear")?;
    let status = chat
        .events
        .try_iter()
        .find(|e| e["type"] == "status" && e.get("session_id").is_some())
        .unwrap();
    assert_ne!(rt.conv.sid, old);
    assert_eq!(status["session_id"], rt.conv.sid);
    assert_eq!(status["history"], json!([]));
    assert_eq!(status["context_pct"], 0);
    assert_eq!(status["shell_allowed"], false);
    assert_eq!(read(&mut rt.local, "third", "deny")["ok"], false);
    assert!(rt.sources.is_empty());
    assert_eq!(rt.conv.data["summary"], "");
    let restored = Conversation::terminal(&rt.p, &rt.folder, &rt.effort, Some(&old))?;
    assert_eq!(restored.history(), saved);
    Ok(())
}

#[test]
fn effort_persists_each_choice_and_rejects_unknown_values() -> Result<()> {
    let mut chat = Chat::new()?;
    let choices = ["none", "low", "medium", "high"];
    for value in choices {
        assert_eq!(chat.pick("/effort", &choices, value)?["effort"], value);
        assert_eq!(chat.rt.effort, value);
        assert_eq!(chat.reload()?.effort(), value);
    }
    assert_eq!(chat.command("/effort MEDIUM")?["effort"], "medium");
    assert!(slash(&mut chat.rt, &mut chat.ui, "/effort unsupported").is_err());
    assert_eq!(chat.rt.effort, "medium");
    assert_eq!(chat.reload()?.effort(), "medium");
    Ok(())
}

#[test]
fn followups_reports_current_setting_and_persists_valid_choices() -> Result<()> {
    let mut chat = Chat::new()?;
    assert!(chat.notice("/followups")?.contains("steer"));
    for (arg, expected) in [("QUEUE", "queue"), ("steer", "steer"), ("queue", "queue")] {
        assert_eq!(
            chat.command(&format!("/followups {arg}"))?["while_working"],
            expected
        );
        assert_eq!(
            chat.reload()?.text("chat", "while_working", "steer"),
            expected
        );
    }
    assert!(slash(&mut chat.rt, &mut chat.ui, "/followups unknown").is_err());
    assert_eq!(
        chat.reload()?.text("chat", "while_working", "steer"),
        "queue"
    );
    assert!(chat.notice("/followups")?.contains("queue"));
    Ok(())
}

#[test]
fn sources_select_captured_text_and_reject_stale_references() -> Result<()> {
    let mut chat = Chat::new()?;
    let file = chat.rt.folder.join("notes.txt");
    fs::write(&file, "original excerpt")?;
    chat.rt.sources = vec![fs::read_to_string(&file)?, "second excerpt".into()];
    fs::write(&file, "replacement text")?;
    let selected = chat.pick("/sources", &["S1", "S2"], "S2")?;
    assert_eq!(selected["text"], "second excerpt");
    for arg in ["S1", "[S1]", "s1"] {
        assert_eq!(chat.notice(&format!("/sources {arg}"))?, "original excerpt");
    }
    let missing = chat.notice("/sources S3")?;
    assert!(!missing.contains("excerpt"));
    chat.rt.sources.clear();
    assert_eq!(chat.notice("/sources S1")?, missing);
    Ok(())
}

#[test]
fn recovery_explains_unresolved_actions_without_replaying_them() -> Result<()> {
    let mut chat = Chat::new()?;
    let rt = &mut chat.rt;
    rt.local.finish_turn(true).unwrap();
    let journal =
        rt.p.state
            .join("sessions/recovery")
            .join(&rt.conv.sid)
            .join("task.json");
    let mut ledger: Value = serde_json::from_slice(&fs::read(&journal)?)?;
    let receipt = |key: &str, status: &str| {
        json!({
            "op":"run_command","key":key,"status":status,"path":"","before":"","after":"","at":1.0
        })
    };
    ledger["actions"] = json!([
        receipt("first", "pending"),
        receipt("second", "pending"),
        receipt("third", "uncertain")
    ]);
    crate::profile::atomic(&journal, &serde_json::to_vec(&ledger)?)?;
    rt.local = jarvis_local::Local::new(
        rt.folder.clone(),
        rt.p.state.clone(),
        &rt.conv.sid,
        "ask",
        false,
    )
    .unwrap();
    let before = fs::read(&journal)?;
    let state = rt.local.recovery();
    let report = chat.notice("/recovery")?.to_lowercase();
    assert_eq!(fs::read(journal)?, before);
    assert_eq!(chat.rt.local.recovery(), state);
    assert!(
        report.contains("pending 2") && report.contains("uncertain 1"),
        "{report}"
    );
    assert!(
        report.contains("may have run") && report.contains("retry as needed"),
        "{report}"
    );
    Ok(())
}

#[test]
fn context_reports_turns_budgets_and_summary_state() -> Result<()> {
    let mut chat = Chat::new()?;
    chat.rt.context = 8192;
    chat.rt.conv.append("Question", "Answer", vec![], "", "");
    let first = chat.notice("/context")?.replace(',', "");
    for label in [
        "8192",
        "tokens",
        "%",
        "1 turn",
        "Prompt and tools",
        "Memory",
        "No summary",
    ] {
        assert!(first.contains(label), "{first}");
    }
    chat.rt.conv.data["summary"] = json!("private summary contents");
    let second = chat.notice("/context")?;
    assert!(second.contains("Summarized"), "{second}");
    assert!(!second.contains("private summary contents"));
    Ok(())
}

#[test]
fn spotify_explains_invalid_actions_before_sign_in() -> Result<()> {
    let mut chat = Chat::new()?;
    chat.rt.p.state = chat.tmp.path().join("signed-out");
    for line in [
        "/spotify",
        "/spotify status",
        "/spotify login",
        "/spotify logout",
    ] {
        assert!(chat.notice(line)?.contains("jarvis login"));
    }
    let usage = chat.notice("/spotify unknown")?;
    for action in ["/spotify", "status", "login", "logout"] {
        assert!(usage.contains(action), "{usage}");
    }
    Ok(())
}

#[test]
fn compact_keeps_the_latest_exchange_and_refreshes_saved_context() -> Result<()> {
    let socket = std::net::TcpListener::bind("127.0.0.1:0")?;
    let mut chat = Chat::with_server(&format!("http://{}", socket.local_addr()?))?;
    let summary = "summary ".repeat(100);
    let server = gateway::serve(socket, vec![json!({"role":"assistant","content":summary})]);
    let rt = &mut chat.rt;
    rt.context = 1024;
    rt.conv.data["summary"] = json!("Previous decision");
    rt.conv.append("Old question", "Old answer", vec![], "", "");
    rt.conv
        .append("Latest question", "Latest answer", vec![], "", "");
    let latest = rt.conv.turns()[1].clone();
    rt.conv.save(&rt.p)?;
    slash(rt, &mut chat.ui, "/compact")?;
    let requests = server.join().unwrap();
    assert_eq!(requests.len(), 1);
    let input = requests[0]["messages"][1]["content"].as_str().unwrap();
    assert!(input.contains("Previous decision") && input.contains("Old answer"));
    assert!(!input.contains("Latest question") && !input.contains("Latest answer"));
    let saved = Conversation::terminal(&rt.p, &rt.folder, &rt.effort, Some(&rt.conv.sid))?;
    assert_eq!(saved.turns(), &[latest]);
    assert_eq!(saved.data["summary"], summary);
    let used = saved.meta["context_tokens"].as_u64().unwrap() as usize;
    assert!(
        used >= summary.len().div_ceil(4),
        "summary missing from {used} tokens"
    );
    let status = chat
        .events
        .try_iter()
        .find(|e| e.get("context_pct").is_some())
        .expect("missing context update after compaction");
    assert_eq!(status["context_pct"], used * 100 / rt.context);
    Ok(())
}

#[test]
fn compact_preserves_history_on_empty_summary_or_concurrent_save() -> Result<()> {
    for conflict in [false, true] {
        let socket = std::net::TcpListener::bind("127.0.0.1:0")?;
        let mut chat = Chat::with_server(&format!("http://{}", socket.local_addr()?))?;
        let rt = &mut chat.rt;
        rt.conv.append("First", "One", vec![], "", "");
        rt.conv.append("Second", "Two", vec![], "", "");
        rt.conv.save(&rt.p)?;
        let original = rt.conv.data.clone();
        let mut saved = Conversation::terminal(&rt.p, &rt.folder, &rt.effort, Some(&rt.conv.sid))?;
        if conflict {
            saved.append("Third", "From another terminal", vec![], "", "");
            saved.save(&rt.p)?;
        }
        let summary = if conflict { "Stale summary" } else { " " };
        let server = gateway::serve(socket, vec![json!({"role":"assistant","content":summary})]);
        assert!(slash(rt, &mut chat.ui, "/compact").is_err());
        assert_eq!(server.join().unwrap().len(), 1);
        assert_eq!(rt.conv.data, original);
        let reopened = Conversation::terminal(&rt.p, &rt.folder, &rt.effort, Some(&rt.conv.sid))?;
        assert_eq!(reopened.history(), saved.history());
    }
    Ok(())
}

#[test]
fn compact_without_older_turns_keeps_the_current_exchange() -> Result<()> {
    let mut chat = Chat::new()?;
    chat.rt.conv.append("Latest", "Answer", vec![], "", "");
    let before = chat.rt.conv.data.clone();
    assert_eq!(chat.command("/compact")?["type"], "notice");
    assert_eq!(chat.rt.conv.data, before);
    Ok(())
}

#[test]
fn a_paused_stream_displays_the_last_complete_burst() -> Result<()> {
    use std::io::{BufRead, BufReader, Read, Write};
    let listener = std::net::TcpListener::bind("127.0.0.1:0")?;
    let mut chat = Chat::with_server(&format!("http://{}", listener.local_addr()?))?;
    let (release, resume) = mpsc::channel();
    let expected = "A small burst before the pause.";
    thread::scope(|scope| -> Result<()> {
        let server = scope.spawn(move || -> Result<()> {
            let mut socket = loop {
                let (mut sock, _) = listener.accept()?;
                sock.set_read_timeout(Some(Duration::from_secs(5)))?;
                let mut reader = BufReader::new(&sock);
                let mut first = String::new();
                reader.read_line(&mut first)?;
                let mut size = 0;
                for line in (&mut reader).lines() {
                    let line = line?;
                    if line.is_empty() {
                        break;
                    }
                    if let Some(n) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                        size = n.trim().parse()?;
                    }
                }
                reader.read_exact(&mut vec![0; size])?;
                if first.contains("/gateway/v1/chat/ws") {
                    sock.write_all(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")?;
                    continue;
                }
                break sock;
            };
            let mut burst = String::from("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n");
            for text in ["A small ", "burst ", "before the ", "pause."] {
                let row = json!({"choices":[{"index":0,"delta":{"content":text},"finish_reason":null}]});
                burst.push_str(&format!("data: {row}\n\n"));
            }
            socket.write_all(burst.as_bytes())?;
            resume.recv_timeout(Duration::from_secs(5))?;
            socket.write_all(b"data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")?;
            Ok(())
        });
        let client = scope.spawn(|| {
            chat.rt
                .turn("Show the draft", &AtomicBool::new(false), &mut chat.ui)
        });
        let mut visible = String::new();
        while let Ok(event) = chat.events.recv_timeout(Duration::from_secs(2)) {
            if event["type"] == "delta" {
                visible.push_str(event["text"].as_str().unwrap());
                if visible == expected {
                    break;
                }
            }
        }
        release.send(())?;
        server.join().unwrap()?;
        assert_eq!(client.join().unwrap()?, expected);
        assert_eq!(visible, expected);
        Ok(())
    })
}

#[test]
fn submitted_media_is_private_reusable_and_referenced_after_resume() -> Result<()> {
    let socket = std::net::TcpListener::bind("127.0.0.1:0")?;
    let mut chat = Chat::with_server(&format!("http://{}", socket.local_addr()?))?;
    chat.rt.vision = true;
    let source = chat.rt.folder.join("sensitive original.png");
    let png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
    let mut bytes = vec![
        137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 13, 73, 72, 68, 82, 0, 0, 0, 1, 0, 0, 0, 1, 8, 4,
        0, 0, 0, 181, 28, 12, 2, 0, 0, 0, 11, 73, 68, 65, 84, 120, 218, 99, 100, 248, 15, 0, 1, 5,
        1, 1, 39, 24, 227, 102, 0, 0, 0, 0, 73, 69, 78, 68, 174, 66, 96, 130,
    ];
    let clipboard = bytes.clone();
    bytes.extend_from_slice(b"private trailer");
    fs::write(&source, &bytes)?;
    chat.rt.conv.meta["title"] = json!("Pictures");
    let server = gateway::serve(
        socket,
        vec![json!({"role":"assistant","content":"Received."})],
    );
    handle(
        &mut chat.rt,
        &mut chat.ui,
        json!({"type":"submit","text":"Compare","attachments":[{"path":source},{"mime":"image/png","base64":png}]}),
    )?;
    let requests = server.join().unwrap();
    assert_eq!(
        requests[0]["messages"].as_array().unwrap().last().unwrap()["content"]
            .as_array()
            .unwrap()
            .len(),
        3
    );
    fs::remove_file(&source)?;
    let sid = chat.rt.conv.sid.clone();
    let saved = Conversation::terminal(&chat.rt.p, &chat.rt.folder, "low", Some(&sid))?;
    let message = saved.history()[0]["content"].as_str().unwrap().to_owned();
    let uid = saved.turns()[0]["uid"].as_str().unwrap();
    for (n, expected) in [(1, &bytes), (2, &clipboard)] {
        let path = format!("sessions/{sid}/media/{uid}-{n}.png");
        assert!(message.contains(&format!("Image {n}: {path}")), "{message}");
        let file = chat.rt.p.state.join(&path);
        assert_eq!(fs::read(&file)?, *expected);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(fs::metadata(&file)?.permissions().mode() & 0o777, 0o600);
            assert_eq!(
                fs::metadata(file.parent().unwrap())?.permissions().mode() & 0o777,
                0o700
            );
        }
        assert_eq!(
            jarvis_media::prepare(&[json!({"path":file})])
                .map_err(anyhow::Error::msg)?
                .len(),
            1
        );
    }
    let future = json!(saved.messages(100000)).to_string();
    for forbidden in ["data:image/", "private trailer", "sensitive original", png] {
        assert!(!future.contains(forbidden));
        assert!(!saved.data.to_string().contains(forbidden));
    }
    assert!(chat.events.try_iter().any(|e| {
        e["text"]
            .as_str()
            .is_some_and(|s| s.contains(&format!("sessions/{sid}/media/")))
    }));
    storage::forget(&chat.rt.p, true)?;
    assert!(!chat.rt.p.state.join("sessions").exists());
    Ok(())
}

#[test]
fn busy_slash_handles_safe_commands_immediately_and_queues_disruptive_ones() -> Result<()> {
    let mut chat = Chat::new()?;
    chat.ui.status(&chat.rt, false);
    let _ = chat.events.try_iter().count();
    let (relay_tx, relay_rx) = mpsc::channel();
    let exiting = Arc::new(AtomicBool::new(false));
    handle_busy_slash("/context", &chat.ui.live, &chat.ui.tx, &relay_tx, &exiting);
    let ev = chat.events.try_recv()?;
    assert_eq!(ev["type"], "notice");
    assert!(ev["text"].as_str().unwrap().contains("Context"));

    handle_busy_slash(
        "/time-format 24h",
        &chat.ui.live,
        &chat.ui.tx,
        &relay_tx,
        &exiting,
    );
    let ev = chat.events.try_recv()?;
    assert_eq!(ev["type"], "status");
    assert_eq!(ev["time_format"], "24h");
    let sync = relay_rx.try_recv()?;
    assert_eq!(sync["type"], "sync_state");
    assert_eq!(sync["key"], "time_format");
    assert_eq!(sync["value"], "24h");

    handle_busy_slash(
        "/rename Working Title",
        &chat.ui.live,
        &chat.ui.tx,
        &relay_tx,
        &exiting,
    );
    let ev = chat.events.try_recv()?;
    assert_eq!(ev["type"], "status");
    assert_eq!(ev["title"], "Working Title");
    let sync = relay_rx.try_recv()?;
    assert_eq!(sync["type"], "sync_state");
    assert_eq!(sync["key"], "title");
    assert_eq!(sync["value"], "Working Title");

    handle_busy_slash("/wake on", &chat.ui.live, &chat.ui.tx, &relay_tx, &exiting);
    let queued = relay_rx.try_recv()?;
    assert_eq!(queued["type"], "queue");
    assert_eq!(queued["text"], "/wake on");
    Ok(())
}

#[test]
fn system_prompt_includes_clock_format_cleanup_and_inline_script_guidance() -> Result<()> {
    let mut chat = Chat::new()?;
    let prompt_12 = chat.rt.system_prompt_for_test();
    assert!(prompt_12.contains("12-hour syntax"));
    assert!(prompt_12.contains("temporary script files"));
    assert!(prompt_12.contains("Clean up any temporary files"));
    chat.rt.p.set_text("chat", "time_format", "24h").unwrap();
    let prompt_24 = chat.rt.system_prompt_for_test();
    assert!(prompt_24.contains("24-hour syntax"));
    Ok(())
}
