//! Real HTTP framing over loopback, no gateway, user accounts, or model.
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
    thread,
    time::{Duration, Instant},
};

use jarvis_gateway::{
    Gateway, artifact_path, format_usage_lines, login, logout, normalize_server_url,
};
use serde_json::{Value, json};
use tempfile::TempDir;

static RUN: AtomicBool = AtomicBool::new(false);
const AUTH: &str = "tester-auth.json";
const FRESH: u64 = 9_999_999_999;
const WAIT: Duration = Duration::from_secs(5);

/// A chat socket message as the contract gives it, with these fields filled in.
fn told(channel: &str, kind: &str, fields: Value) -> Value {
    let shared: Value =
        serde_json::from_str(include_str!("../../../contracts/messages.json")).unwrap();
    let shape = &shared[channel][kind];
    assert!(shape.is_object(), "{channel} has no {kind}");
    let mut message = shape["required"].clone();
    for (name, value) in fields.as_object().unwrap() {
        let known = !shape["required"][name].is_null() || !shape["optional"][name].is_null();
        assert!(known, "{channel} {kind}: {name}");
        message[name] = value.clone();
    }
    message["type"] = json!(kind);
    message
}

struct Request {
    method: String,
    route: String,
    bearer: String,
    body: Value,
    raw: Vec<u8>,
}

fn receive(socket: &TcpStream) -> Request {
    // Winsock can propagate the nonblocking listener mode to accepted connections.
    socket.set_nonblocking(false).unwrap();
    socket.set_read_timeout(Some(WAIT)).unwrap();
    let mut reader = BufReader::new(socket);
    let mut request = String::new();
    reader.read_line(&mut request).unwrap();
    let mut fields = request.split_whitespace();
    let method = fields.next().unwrap().to_owned();
    let route = fields.next().unwrap().to_owned();
    let mut bearer = String::new();
    let mut kind = String::new();
    let mut length = 0;
    for line in (&mut reader).lines() {
        let header = line.unwrap();
        if header.is_empty() {
            break;
        }
        let (key, value) = header.split_once(':').unwrap();
        match key.to_ascii_lowercase().as_str() {
            "authorization" => bearer = value.trim().into(),
            "content-type" => kind = value.trim().into(),
            "content-length" => length = value.trim().parse().unwrap(),
            _ => (),
        }
    }
    let mut raw = vec![0; length];
    reader.read_exact(&mut raw).unwrap();
    let body = if length == 0 || kind == "application/octet-stream" {
        Value::Null
    } else {
        serde_json::from_slice(&raw).unwrap()
    };
    Request {
        method,
        route,
        bearer,
        body,
        raw,
    }
}

fn respond(mut socket: TcpStream, status: u16, headers: &str, text: impl AsRef<str>) {
    let text = text.as_ref();
    write!(socket,"HTTP/1.1 {status} Response\r\n{headers}Content-Length: {}\r\nConnection: close\r\n\r\n{text}",text.len()).unwrap();
}

fn reply(socket: TcpStream, body: Value) {
    respond(
        socket,
        200,
        "Content-Type: application/json\r\n",
        body.to_string(),
    )
}

fn serve(
    count: usize,
    handler: impl Fn(usize, Request, TcpStream) + Send + 'static,
) -> (String, thread::JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let server = format!("http://{}", listener.local_addr().unwrap());
    listener.set_nonblocking(true).unwrap();
    let worker = thread::spawn(move || {
        let mut i = 0;
        while i < count {
            let start = Instant::now();
            let socket = loop {
                match listener.accept() {
                    Ok((socket, _)) => break socket,
                    Err(e)
                        if e.kind() == std::io::ErrorKind::WouldBlock && start.elapsed() < WAIT =>
                    {
                        thread::sleep(Duration::from_millis(1))
                    }
                    Err(e) => panic!("Missing request {i}: {e}"),
                }
            };
            let req = receive(&socket);
            if req.route == "/gateway/v1/chat/ws" {
                respond(socket, 404, "", "");
                continue;
            }
            handler(i, req, socket);
            i += 1;
        }
    });
    (server, worker)
}

fn save(state: &Path, server: &str, expires: u64) {
    fs::write(
        state.join(AUTH),
        json!({
            "server":server,"access_token":"fixture","refresh_token":"abc","expires_at":expires,
        })
        .to_string(),
    )
    .unwrap();
}

fn fixture(server: &str, expires: u64) -> (TempDir, Gateway) {
    let state = TempDir::new().unwrap();
    save(state.path(), server, expires);
    let gateway = Gateway::new(state.path().into()).unwrap();
    (state, gateway)
}

fn start() -> Value {
    json!({"user_code":"ABCD-EFGH","device_code":"fixture-device","verification_uri":"https://example.org/device",
           "verification_uri_complete":"https://example.org/device?code=ABCD-EFGH","interval":1,"expires_in":10})
}

fn rotated() -> Value {
    json!({"access_token":"renewed","refresh_token":"replacement","expires_in":3600})
}

fn complete() -> Value {
    json!({"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]})
}

#[test]
fn server_addresses_are_checked_as_the_server_checks_its_own() {
    let shared: Value =
        serde_json::from_str(include_str!("../../../contracts/cases/server_address.json")).unwrap();
    for case in shared.as_array().unwrap() {
        let read = normalize_server_url(case["address"].as_str().unwrap());
        match (case["is"].as_str(), case["refused"].as_str()) {
            (Some(address), _) => assert_eq!(read.as_deref(), Ok(address)),
            (_, Some(why)) => {
                let words = jarvis_contracts::TEXTS.at("server_address").at(why).words();
                assert_eq!(read.unwrap_err(), words, "{case}");
            }
            _ => panic!("{case}"),
        }
    }
}

#[test]
fn server_validation_and_legacy_identity() {
    assert_eq!(
        normalize_server_url(" HTTPS://ExAmPlE.org/Base/// ").unwrap(),
        "https://example.org/Base"
    );
    assert_eq!(
        normalize_server_url("http://[::1]:234/").unwrap(),
        "http://[::1]:234"
    );
    for invalid in [
        "http://example.org",
        "https://a@host",
        "https://host?x",
        "https://host#x",
        "https://host/../path",
        "https://host\\@other",
        "https://host/%2E%2e",
        "http://127.1",
        "https:///missing",
        "https://host:99999",
    ] {
        assert!(normalize_server_url(invalid).is_err(), "{invalid}");
    }
    let (state, gateway) = fixture("https://example.org", FRESH);
    assert_eq!(
        gateway.scope(),
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    );
    for route in [
        "https://example.org",
        "//example.org",
        "/gateway/v1/../../else",
        "/gateway/v1/%2e%2e/file",
    ] {
        assert!(
            gateway
                .request("GET", route, &Value::Null, &RUN)
                .unwrap_err()
                .contains("Invalid gateway")
        );
    }
    save(state.path(), "https://example.net", FRESH);
    assert!(gateway.usage(&RUN).unwrap_err().contains("sign-in changed"));
    fs::remove_file(state.path().join(AUTH)).unwrap();
    assert!(gateway.usage(&RUN).unwrap_err().contains("Not signed in"));
}

#[test]
fn browser_grant_existing_login_and_logout() {
    let (server, worker) = serve(5, |i, r, s| match i {
        0 => {
            assert_eq!(r.route, "/base/device/start");
            assert!(r.bearer.is_empty());
            reply(s, start())
        }
        1 | 2 => {
            assert_eq!(r.route, "/base/device/token");
            assert_eq!(
                r.body["grant_type"],
                "urn:ietf:params:oauth:grant-type:device_code"
            );
            assert_eq!(r.body["device_code"], "fixture-device");
            if i == 1 {
                respond(
                    s,
                    400,
                    "",
                    json!({"error":"authorization_pending"}).to_string(),
                )
            } else {
                reply(s, rotated())
            }
        }
        3 => {
            assert_eq!(r.route, "/base/gateway/v1/usage");
            assert_eq!(r.bearer, "Bearer renewed");
            reply(s, json!({"tier":"T1"}))
        }
        _ => {
            assert_eq!(r.route, "/base/device/logout");
            assert_eq!(r.body["refresh_token"], "replacement");
            reply(s, json!({}))
        }
    });
    let server = format!("{server}/base");
    let folder = TempDir::new().unwrap();
    let state = folder.path().join("new");
    let mut output = String::new();
    login(&state, &server, true, &mut |s| output.push_str(s), &RUN).unwrap();
    assert!(
        output.contains("https://example.org/device?code=ABCD-EFGH")
            && !output.contains("fixture-device")
    );
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(&state).unwrap().permissions().mode() & 0o777,
            0o700
        );
        for file in [AUTH, "tester-auth.lock"] {
            assert_eq!(
                fs::metadata(state.join(file)).unwrap().permissions().mode() & 0o777,
                0o600
            );
        }
    }
    assert!(login(&state, "https://example.org", true, &mut |_| panic!(), &RUN).is_err());
    login(
        &state,
        &server,
        true,
        &mut |s| assert_eq!(s, "Already signed in."),
        &RUN,
    )
    .unwrap();
    assert_eq!(
        logout(&state).unwrap(),
        json!({"signed_out":true,"revoked":true,"server":server})
    );
    assert_eq!(logout(&state).unwrap()["signed_out"], false);
    assert!(!state.join(AUTH).exists());
    worker.join().unwrap();
}

#[test]
fn denial_and_corrupt_state_are_not_silently_replaced() {
    let (server, worker) = serve(2, |i, _, s| {
        if i == 0 {
            reply(s, start())
        } else {
            respond(s, 400, "", json!({"error":"access_denied"}).to_string())
        }
    });
    let state = TempDir::new().unwrap();
    assert!(
        login(state.path(), &server, false, &mut |_| {}, &RUN)
            .unwrap_err()
            .contains("denied")
    );
    worker.join().unwrap();
    let path = state.path().join(AUTH);
    assert!(!path.exists());
    fs::write(&path, "{").unwrap();
    let err = login(state.path(), &server, true, &mut |_| {}, &RUN).unwrap_err();
    assert!(err.contains("jarvis login --server"));
    assert_eq!(fs::read_to_string(path).unwrap(), "{");
}

#[test]
fn rotating_grant_is_shared_by_parallel_clients() {
    let (server, worker) = serve(3, |i, r, s| {
        if i == 0 {
            assert_eq!(r.route, "/device/token");
            assert!(r.bearer.is_empty());
            assert_eq!(
                r.body,
                json!({"grant_type":"refresh_token","refresh_token":"abc"})
            );
            thread::sleep(Duration::from_millis(80));
            reply(s, rotated());
        } else {
            assert_eq!(r.route, "/gateway/v1/usage");
            assert_eq!(r.bearer, "Bearer renewed");
            reply(s, json!({"tier":"T2"}));
        }
    });
    let (state, gateway) = fixture(&server, 0);
    let other = Gateway::new(state.path().into()).unwrap();
    thread::scope(|s| {
        let parallel = s.spawn(|| other.usage(&RUN).unwrap());
        assert_eq!(gateway.usage(&RUN).unwrap(), parallel.join().unwrap());
    });
    worker.join().unwrap();
    let saved: Value = serde_json::from_slice(&fs::read(state.path().join(AUTH)).unwrap()).unwrap();
    assert_eq!(saved["login_id"], gateway.scope());
    assert_eq!(saved["refresh_token"], "replacement");
    assert_eq!(
        Gateway::new(state.path().into()).unwrap().scope(),
        gateway.scope()
    );
}

#[test]
fn cancellation_releases_caller_but_dispatched_refresh_finishes() {
    let (unblock, wait) = mpsc::channel();
    let cancel = Arc::new(AtomicBool::new(false));
    let trigger = cancel.clone();
    let (server, worker) = serve(2, move |i, r, s| {
        if i == 0 {
            assert_eq!(r.route, "/device/token");
            trigger.store(true, Ordering::Release);
            wait.recv_timeout(WAIT).unwrap();
            reply(s, rotated());
        } else {
            assert_eq!(r.bearer, "Bearer renewed");
            reply(s, json!({}));
        }
    });
    let (state, gateway) = fixture(&server, 0);
    let start = Instant::now();
    assert!(gateway.usage(&cancel).unwrap_err().contains("cancelled"));
    assert!(start.elapsed() < Duration::from_secs(1));
    unblock.send(()).unwrap();
    drop(gateway);
    Gateway::new(state.path().into())
        .unwrap()
        .usage(&RUN)
        .unwrap();
    worker.join().unwrap();
}

#[test]
fn refresh_cannot_replace_another_login() {
    let state = TempDir::new().unwrap();
    let folder = state.path().to_owned();
    let (server, worker) = serve(1, move |_, _, s| {
        save(&folder, "https://example.net", FRESH);
        reply(s, rotated());
    });
    save(state.path(), &server, 0);
    let err = Gateway::new(state.path().into())
        .unwrap()
        .usage(&RUN)
        .unwrap_err();
    assert!(err.contains("sign-in changed"));
    assert_eq!(
        Gateway::new(state.path().into()).unwrap().server(),
        "https://example.net"
    );
    worker.join().unwrap();
}

#[test]
fn unauthorized_refreshes_once_only() {
    let (server, worker) = serve(3, |i, r, s| match i {
        1 => {
            assert_eq!(r.route, "/device/token");
            reply(s, rotated())
        }
        _ => {
            assert_eq!(
                r.bearer,
                if i == 0 {
                    "Bearer fixture"
                } else {
                    "Bearer renewed"
                }
            );
            respond(
                s,
                401,
                "",
                json!({"error":{"type":"invalid_token"}}).to_string(),
            )
        }
    });
    let (_state, gateway) = fixture(&server, FRESH);
    assert!(
        gateway
            .chat(json!({}), &RUN, &mut |_| {})
            .unwrap_err()
            .contains("401")
    );
    worker.join().unwrap();
}

#[test]
fn probe_uses_only_public_metadata_and_quota_windows_are_local() {
    let (server, worker) = serve(2, |i, r, s| {
        assert_eq!(r.method, "GET");
        if i == 0 {
            assert_eq!(r.route, "/gateway/v1/models");
            reply(
                s,
                json!({"data":[{"id":"broken\nname"},{"id":"first"},{"id":"model","display_name":"Demo",
                "status":{"value":"loaded"},"context_length":8192,"vision":false},{"id":"model"}]}),
            )
        } else {
            assert_eq!(r.route, "/gateway/v1/usage");
            reply(
                s,
                json!({"tier":"T1","five_hours":{"used":500000,"limit":1000000,"resets":1800000000},
                "week":{"used":2,"limit":null},"upload":{"used":1000,"limit":2000}}),
            )
        }
    });
    let (_state, gateway) = fixture(&server, FRESH);
    let probe = gateway.probe(Some("model"), &RUN).unwrap();
    assert_eq!(probe["state"], "loaded");
    assert_eq!(probe["context"], 8192);
    assert_eq!(probe["pictures"], false);
    let shared = told("answer", "/gateway/v1/usage", json!({}));
    assert_eq!(
        format_usage_lines(&shared, false),
        [
            "Tier: T1",
            "5-hour      10  (unlimited)",
            "Weekly      10  (unlimited)"
        ]
    );
    let usage = gateway.usage(&RUN).unwrap();
    let lines = format_usage_lines(&usage, false);
    assert!(lines[1].contains("50%") && lines[1].contains("resets"));
    assert!(lines[2].contains("unlimited"));
    assert!(!lines[2].contains("[---"));
    assert!(lines[3].contains("1.0 KB"));
    assert_eq!(usage["five_hours"]["resets"], 1800000000);
    worker.join().unwrap();
}

#[test]
fn streaming_preserves_fragmented_tools_and_deduplicates_warning() {
    let (server, worker) = serve(2, |i, r, mut s| {
        assert_eq!(r.route, "/gateway/v1/chat/completions");
        assert_eq!(r.body["stream"], i == 0);
        let warning = "X-Jarvis-Usage-Warning: week at 80%\r\n";
        if i == 1 {
            respond(s, 200, warning, complete().to_string());
            return;
        }
        let events = [
            json!({"model":"demo","choices":[{"delta":{"reasoning_content":"idea"}}]}),
            json!({"choices":[{"delta":{"content":"café","tool_calls":[
                {"index":1,"id":"two","function":{"name":"web_","arguments":"{"}},
                {"index":0,"id":"one","function":{"name":"workspace_","arguments":"{\"path\":"}}
            ]}}]}),
            json!({"choices":[{"finish_reason":"tool_calls","delta":{"tool_calls":[
                {"index":0,"function":{"name":"list","arguments":"\"a\"}"}},
                {"index":1,"function":{"name":"read","arguments":"}"}}
            ]}}]}),
            json!({"choices":[],"usage":{"completion_tokens":8},"timings":{"predicted_ms":10}}),
        ];
        let mut body = String::from(": keep-alive\r\n\r\n");
        for event in events {
            body.push_str(&format!("data: {event}\r\n\r\n"))
        }
        body.push_str("data: [DONE]\n\n");
        write!(s,"HTTP/1.1 200 OK\r\n{warning}Content-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n").unwrap();
        for part in body.as_bytes().chunks(3) {
            write!(s, "{:x}\r\n", part.len()).unwrap();
            s.write_all(part).unwrap();
            s.write_all(b"\r\n").unwrap();
        }
        let _ = s.write_all(b"0\r\n\r\n");
    });
    let (_state, gateway) = fixture(&server, FRESH);
    let mut deltas = vec![];
    let result = gateway
        .chat(json!({}), &RUN, &mut |v| deltas.push(v))
        .unwrap();
    assert_eq!(deltas.len(), 3);
    assert_eq!(deltas[1]["tool_calls"][0]["function"]["name"], "web_");
    let message = &result["choices"][0]["message"];
    assert_eq!(message["content"], "café");
    assert_eq!(message["reasoning_content"], "idea");
    assert_eq!(
        message["tool_calls"][0],
        json!({"id":"one","type":"function","function":{"name":"workspace_list","arguments":"{\"path\":\"a\"}"}})
    );
    assert_eq!(
        message["tool_calls"][1]["function"],
        json!({"name":"web_read","arguments":"{}"})
    );
    assert_eq!(result["usage"]["completion_tokens"], 8);
    assert_eq!(result["timings"]["predicted_ms"], 10);
    assert_eq!(result["choices"][0]["finish_reason"], "tool_calls");
    assert_eq!(result["usage_warning"], "Usage warning: week at 80%");
    let whole = gateway
        .chat(json!({"stream":false}), &RUN, &mut |_| panic!())
        .unwrap();
    assert_eq!(whole, complete());
    worker.join().unwrap();
}

#[test]
fn broken_draft_or_stream_error_is_final() {
    for end in [
        "",
        "data: [DONE]\n",
        "data: broken\n",
        "data: {\"error\":{\"message\":\"private\"}}\ndata: [DONE]\n",
    ] {
        let (server, worker) = serve(1, move |_, _, s| {
            let content = json!({"choices":[{"delta":{"content":"draft"}}]});
            respond(s, 200, "", format!("data: {content}\n{end}"));
        });
        let (_state, gateway) = fixture(&server, FRESH);
        let mut text = Vec::new();
        let err = gateway
            .chat(json!({}), &RUN, &mut |d| text.push(d))
            .unwrap_err();
        assert_eq!(text, [json!({"content":"draft"})]);
        assert!(!err.contains("private") && !err.contains("connect"));
        worker.join().unwrap();
    }
}

#[test]
fn refusal_retry_requires_known_non_delivery() {
    let (server, worker) = serve(3, |i, r, s| {
        assert_eq!(r.body, json!({"stream":true,"messages":[]}));
        match i {
            0 => respond(
                s,
                409,
                "Retry-After: 0\r\n",
                json!({"error":{"code":"busy"}}).to_string(),
            ),
            1 => respond(
                s,
                503,
                "Retry-After: 0\r\nJarvis-Dispatch: not-started\r\n",
                json!({"error":{"type":"upstream"}}).to_string(),
            ),
            _ => reply(s, complete()),
        }
    });
    let (_state, gateway) = fixture(&server, FRESH);
    assert_eq!(
        gateway
            .chat(json!({"messages":[]}), &RUN, &mut |_| {})
            .unwrap(),
        complete()
    );
    worker.join().unwrap();
    for (status, headers) in [
        (429, "Retry-After: 0\r\nJarvis-Dispatch: not-started\r\n"),
        (503, "Retry-After: 0\r\n"),
        (409, "Retry-After: 11\r\n"),
        (409, ""),
    ] {
        let (server, worker) = serve(1, move |_, _, s| {
            respond(
                s,
                status,
                headers,
                json!({"error":{"code":"busy","message":"Refusal","resets_at":1800000000}})
                    .to_string(),
            );
        });
        let (_state, gateway) = fixture(&server, FRESH);
        let message = gateway.chat(json!({}), &RUN, &mut |_| {}).unwrap_err();
        assert!(message.starts_with("Refusal"));
        assert_eq!(message.contains("local time"), status == 429);
        worker.join().unwrap();
    }
}

#[test]
fn stalled_headers_and_partial_lines_can_be_cancelled() {
    for partial in [false, true] {
        let (release, wait) = mpsc::channel();
        let cancel = Arc::new(AtomicBool::new(false));
        let flag = cancel.clone();
        let (server, worker) = serve(1, move |_, _, mut s| {
            if partial {
                s.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\ndata: {")
                    .unwrap();
            }
            thread::sleep(Duration::from_millis(50));
            flag.store(true, Ordering::Release);
            wait.recv_timeout(WAIT).unwrap();
        });
        let (_state, gateway) = fixture(&server, FRESH);
        let start = Instant::now();
        assert!(
            gateway
                .chat(json!({}), &cancel, &mut |_| panic!())
                .unwrap_err()
                .contains("cancelled")
        );
        assert!(start.elapsed() < Duration::from_secs(1));
        release.send(()).unwrap();
        worker.join().unwrap();
    }
}

#[test]
fn deadline_includes_waiting_for_headers() {
    let (release, wait) = mpsc::channel();
    let (server, worker) = serve(1, move |_, _, _s| wait.recv_timeout(WAIT).unwrap());
    let (_state, gateway) = fixture(&server, FRESH);
    let err = gateway
        .chat_with_timeout(
            json!({}),
            &RUN,
            &mut |_| panic!(),
            Duration::from_millis(150),
        )
        .unwrap_err();
    assert!(err.contains("deadline"));
    release.send(()).unwrap();
    worker.join().unwrap();
}

#[test]
fn revision_is_bound_to_path_step_and_exact_utf8_receipt() {
    let (server, worker) = serve(6, |i, r, s| match i {
        0 | 2 => reply(s, complete()),
        1 | 4 => {
            assert!(r.route.ends_with("/file?path=demo+%23%26"));
            reply(
                s,
                json!({"path":"demo #&","revision":"a".repeat(64),"truncated":false,
                "content":"old","conditional_delete":true}),
            );
        }
        3 => {
            assert!(r.route.ends_with("/workspace/update"));
            assert_eq!(
                r.body,
                json!({"path":"demo #&","revision":"a".repeat(64),"content":"é"})
            );
            reply(s, json!({"path":"demo #&","size":2}));
        }
        _ => reply(s, complete()),
    });
    let (_state, mut g) = fixture(&server, FRESH);
    let target = json!({"path":"demo #&"});
    let args = json!({"path":"demo #&","overwrite":true,"content":"é"});
    g.chat(json!({}), &RUN, &mut |_| {}).unwrap();
    assert_eq!(g.execute("workspace_read", &target, &RUN)["text"], "old");
    assert_eq!(g.execute("workspace_write", &args, &RUN)["reason"], "stale");
    g.chat(
        json!({"messages":[{"role":"tool","content":"old"}]}),
        &RUN,
        &mut |_| {},
    )
    .unwrap();
    assert_eq!(g.execute("workspace_write", &args, &RUN)["acted"], true);
    assert_eq!(
        g.execute("workspace_write", &args, &RUN)["dispatched"],
        false
    );
    assert_eq!(g.execute("workspace_read", &target, &RUN)["ok"], true);
    g.clear_revisions();
    g.chat(json!({}), &RUN, &mut |_| {}).unwrap();
    assert_eq!(
        g.execute("workspace_delete", &target, &RUN)["dispatched"],
        false
    );
    worker.join().unwrap();
}

#[test]
fn a_change_names_its_file_as_the_server_writes_it() {
    let revision = "a".repeat(64);
    let held = revision.clone();
    let (server, worker) = serve(5, move |i, r, s| match i {
        // The server joins the accent to its letter when it writes, and answers with that name.
        0 => {
            assert_eq!(r.body["path"], "caf\u{e9}.md");
            reply(s, json!({"path":"caf\u{e9}.md","size":3}));
        }
        // A stored name with separate accents opens under exactly that name.
        1 | 3 => {
            assert!(r.route.ends_with("/file?path=cafe%CC%81.md"), "{}", r.route);
            reply(
                s,
                json!({"path":"cafe\u{301}.md","revision":held,"truncated":false,"content":"old",
                "conditional_delete":true}),
            );
        }
        2 => {
            assert_eq!(r.body["path"], "caf\u{e9}.md");
            assert_eq!(r.body["revision"], held);
            reply(s, json!({"path":"caf\u{e9}.md","size":3}));
        }
        _ => {
            assert_eq!(r.body, json!({"path":"caf\u{e9}.md","revision":held}));
            reply(s, json!({"deleted":"caf\u{e9}.md"}));
        }
    });
    let (_state, mut g) = fixture(&server, FRESH);
    let file = json!({"path":"cafe\u{301}.md"});
    let saved = g.execute(
        "workspace_write",
        &json!({"path":"cafe\u{301}.md","content":"new"}),
        &RUN,
    );
    assert_eq!(saved["acted"], true, "{saved}");
    assert_eq!(saved["path"], "caf\u{e9}.md");
    assert_eq!(
        g.execute("workspace_read", &file, &RUN)["revision"],
        *revision
    );
    // Either spelling names the file that was read.
    let update = json!({"path":"caf\u{e9}.md","content":"new","overwrite":true});
    assert_eq!(g.execute("workspace_write", &update, &RUN)["acted"], true);
    assert_eq!(g.execute("workspace_read", &file, &RUN)["ok"], true);
    assert_eq!(g.execute("workspace_delete", &file, &RUN)["acted"], true);
    worker.join().unwrap();
}

#[test]
fn artifact_crud_uses_shared_read_revision_and_conditional_delete() {
    let path = "artifacts/code/cafe-rust.rs";
    let (server, worker) = serve(6, move |i, r, s| match i {
        0 => {
            assert_eq!(
                r.body,
                json!({"path":path,"content":"old","overwrite":false})
            );
            reply(s, json!({"path":path,"size":3}))
        }
        1 => {
            assert!(r.route.ends_with("/files?path=artifacts%2Fcode"));
            reply(
                s,
                json!({"entries":[
                    {"kind":"file","path":path,"size":3},
                    {"kind":"file","path":"artifacts/code/../hidden","size":1}
                ]}),
            )
        }
        2 | 4 => reply(
            s,
            json!({"path":path,"content":"old","revision":"a".repeat(64),"truncated":false,"conditional_delete":true}),
        ),
        3 => {
            assert_eq!(r.body["revision"], "a".repeat(64));
            assert!(r.route.ends_with("/update"));
            reply(s, json!({"path":path,"size":3}))
        }
        _ => {
            assert!(r.route.ends_with("/delete-if-current"));
            assert_eq!(r.body, json!({"path":path,"revision":"a".repeat(64)}));
            reply(s, json!({"deleted":path}))
        }
    });
    let (_state, mut g) = fixture(&server, FRESH);
    let create = json!({"title":"Café / Rust!","category":"code","kind":"code","language":"rust","content":"old"});
    assert_eq!(artifact_path(&create).unwrap(), path);
    assert_eq!(g.execute("artifact_create", &create, &RUN)["path"], path);
    let files = g.execute("artifact_list", &json!({"category":"code"}), &RUN);
    assert_eq!(files["entries"], json!([path]));
    assert!(!files["text"].as_str().unwrap().contains("hidden"));
    let req = json!({"path":path});
    let update = json!({"path":path,"content":"new"});
    assert_eq!(g.execute("artifact_update", &update, &RUN)["ok"], false);
    assert_eq!(g.execute("workspace_read", &req, &RUN)["ok"], true);
    assert_eq!(g.execute("artifact_update", &update, &RUN)["ok"], true);
    assert_eq!(g.execute("artifact_delete", &req, &RUN)["ok"], false);
    assert_eq!(g.execute("workspace_read", &req, &RUN)["ok"], true);
    assert_eq!(g.execute("artifact_delete", &req, &RUN)["ok"], true);
    worker.join().unwrap();
}

#[test]
fn bad_or_partial_reads_and_old_servers_never_allow_deletion() {
    let (server, worker) = serve(7, |i, r, s| {
        assert_eq!(r.method, "GET");
        let mut data = json!({"path":"a","truncated":false,"revision":"a".repeat(64),
            "content":"text","conditional_delete":true});
        match i {
            0 => data["binary"] = json!(true),
            1 => data["path"] = json!("b"),
            2 => data["revision"] = json!("bad"),
            3 => data["truncated"] = Value::Null,
            4 => data["truncated"] = json!(true),
            5 => data["content"] = json!("<".repeat(5000)),
            _ => data["conditional_delete"] = json!(false),
        }
        reply(s, data);
    });
    let (_state, mut g) = fixture(&server, FRESH);
    let path = json!({"path":"a"});
    for _ in 0..7 {
        g.execute("workspace_read", &path, &RUN);
        let result = g.execute("workspace_delete", &path, &RUN);
        assert_eq!(result["ok"], false);
        assert_eq!(result["dispatched"], false);
    }
    worker.join().unwrap();
}

#[test]
fn a_page_among_the_artifacts_is_no_plain_file() {
    let (server, worker) = serve(1, |_, r, s| {
        assert_eq!(r.body["path"], "site/garden.html");
        reply(s, json!({"path":"site/garden.html","size":4}));
    });
    let (_state, mut g) = fixture(&server, FRESH);
    for path in [
        "artifacts/plans/garden.html",
        "artifacts/plans/more/garden.HTM",
    ] {
        for overwrite in [false, true] {
            let args = json!({"path":path,"content":"<p>x","overwrite":overwrite});
            let said = g.execute("workspace_write", &args, &RUN);
            assert_eq!(said["reason"], "blocked", "{said}");
            assert_eq!(said["dispatched"], false);
            let text = said["text"].as_str().unwrap();
            assert!(
                text.contains("artifact_update") && !text.contains("too old"),
                "{text}"
            );
        }
    }
    let args = json!({"path":"site/garden.html","content":"<p>x"});
    assert_eq!(g.execute("workspace_write", &args, &RUN)["ok"], true);
    worker.join().unwrap();
}

#[test]
fn conflict_consumes_the_read_and_bad_receipt_is_uncertain() {
    let (server, worker) = serve(3, |i, _, s| match i {
        0 => reply(
            s,
            json!({"content":"before","revision":"b".repeat(64),"path":"a","truncated":false}),
        ),
        1 => respond(s, 409, "", json!({"error":"conflict"}).to_string()),
        _ => reply(s, json!({"path":"wrong","size":1})),
    });
    let (_state, mut g) = fixture(&server, FRESH);
    let update = json!({"path":"a","content":"x","overwrite":true});
    g.execute("workspace_read", &json!({"path":"a"}), &RUN);
    let stale = g.execute("workspace_write", &update, &RUN);
    assert_eq!(stale["reason"], "stale");
    assert_eq!(stale["dispatched"], true);
    assert_eq!(
        g.execute("workspace_write", &update, &RUN)["dispatched"],
        false
    );
    let bad = g.execute("workspace_write", &json!({"path":"a","content":"x"}), &RUN);
    assert_eq!(bad["reason"], "uncertain");
    assert_eq!(bad["acted"], false);
    worker.join().unwrap();
}

#[test]
fn research_filters_scope_and_spotify_uses_the_account_route() {
    let (server, worker) = serve(6, |i, r, s| {
        assert_eq!(r.bearer, "Bearer fixture");
        match i {
            0 | 2 => {
                assert!(r.route.ends_with("/web/read"));
                reply(
                    s,
                    json!({"ok":false,"text":"This page has no readable text. Try another source."}),
                )
            }
            1 => {
                assert_eq!(
                    r.body,
                    json!({"query":"site:example.org/product/news/update/11","count":5})
                );
                reply(
                    s,
                    json!({"ok":true,"text":"1. Wrong\n   https://example.org/product/news/update/112\n   Other\n2. Correct\n   https://example.org/product/news/update/11/title\n   Details"}),
                )
            }
            3 => {
                assert_eq!(
                    r.body,
                    json!({"query":"site:reddit.com/r/Coffee/comments/abc","count":5})
                );
                reply(s, json!({"ok":true,"text":"Snippets"}))
            }
            4 => {
                assert!(r.route.ends_with("/reddit/read"));
                assert_eq!(r.body["post_id"], "abc");
                reply(s, json!({"ok":true,"text":"Post","origin":"tool_status"}))
            }
            _ => {
                assert!(r.route.ends_with("/spotify/action"));
                assert_eq!(r.body, json!({"op":"spotify_pause","args":{}}));
                reply(s, json!({"ok":true,"text":"Paused","origin":"system"}))
            }
        }
    });
    let (_state, mut g) = fixture(&server, FRESH);
    let page=g.execute("web_read",&json!({"url":"https://example.org/product/news/update/11/private-slug?private=1#x","find":"private"}),&RUN);
    assert_eq!(page["ok"], true);
    assert!(page["text"].as_str().unwrap().contains("Correct"));
    assert_eq!(page["snippets_only"], true);
    assert!(!page["text"].as_str().unwrap().contains("Wrong"));
    let thread = json!({"url":"https://old.reddit.com/r/Coffee/comments/abc/private?x=2"});
    let snippets = g.execute("web_read", &thread, &RUN);
    assert_eq!(snippets["ok"], false);
    assert!(snippets["text"].as_str().unwrap().contains("Snippets"));
    assert_eq!(
        g.execute("reddit_read", &json!({"post_id":"abc"}), &RUN)["origin"],
        "web"
    );
    assert_eq!(
        g.execute("spotify_pause", &json!({}), &RUN)["origin"],
        "spotify"
    );
    g.configure_tools(20000, ["reddit_read"]);
    assert_eq!(
        g.execute("web_read", &thread, &RUN)["reason"],
        "tool_disabled"
    );
    assert_eq!(
        g.execute("spotify_unknown", &json!({}), &RUN)["dispatched"],
        false
    );
    worker.join().unwrap();
}

#[test]
fn failed_proactive_refresh_does_not_claim_the_action_was_sent() {
    let (server, worker) = serve(1, |_, r, s| {
        assert_eq!(r.route, "/device/token");
        respond(
            s,
            503,
            "",
            json!({"error":{"message":"Sign-in unavailable."}}).to_string(),
        );
    });
    let (_state, mut g) = fixture(&server, 0);
    let result = g.execute(
        "workspace_write",
        &json!({"path":"file","content":"new"}),
        &RUN,
    );
    assert_eq!(result["dispatched"], false);
    assert_eq!(result["uncertain"], false);
    worker.join().unwrap();
}

#[test]
fn a_title_generation_does_not_review_the_workspace_read() {
    let (server, worker) = serve(3, |i, _, s| match i {
        1 => reply(
            s,
            json!({"path":"a","content":"full read","revision":"a".repeat(64),"truncated":false}),
        ),
        _ => reply(s, complete()),
    });
    let (_state, mut g) = fixture(&server, FRESH);
    g.chat(json!({}), &RUN, &mut |_| {}).unwrap();
    g.execute("workspace_read", &json!({"path":"a"}), &RUN);
    g.chat(
        json!({"messages":[{"role":"user","content":"title"}]}),
        &RUN,
        &mut |_| {},
    )
    .unwrap();
    let result = g.execute(
        "workspace_write",
        &json!({"path":"a","overwrite":true,"content":"changed"}),
        &RUN,
    );
    assert_eq!(result["reason"], "stale");
    worker.join().unwrap();
}

#[test]
fn login_rechecks_the_existing_grant_after_its_own_rotation() {
    let (server, worker) = serve(5, |i, r, s| match i {
        0 => reply(s, rotated()),
        1 | 2 => respond(s, 401, "", json!({"error":"invalid_token"}).to_string()),
        3 => {
            assert_eq!(r.route, "/device/start");
            reply(s, start())
        }
        _ => reply(s, json!({"access_token":"new","refresh_token":"different"})),
    });
    let (state, _) = fixture(&server, 0);
    login(state.path(), &server, true, &mut |_| {}, &RUN).unwrap();
    worker.join().unwrap();
    let saved: Value = serde_json::from_slice(&fs::read(state.path().join(AUTH)).unwrap()).unwrap();
    assert_eq!(saved["refresh_token"], "different");
}

#[cfg(feature = "voice")]
#[test]
fn voice_uses_the_active_device_without_opening_audio_hardware() {
    use tokio_tungstenite::tungstenite::{
        Message, accept_hdr,
        handshake::server::{Callback, ErrorResponse, Request, Response},
    };
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let server = format!("http://{}/base", listener.local_addr().unwrap());
    let worker = thread::spawn(move || {
        let (stream, _) = listener.accept().unwrap();
        stream.set_read_timeout(Some(WAIT)).unwrap();
        struct Device;
        impl Callback for Device {
            fn on_request(self, req: &Request, res: Response) -> Result<Response, ErrorResponse> {
                assert_eq!(req.uri().path(), "/base/gateway/v1/listen");
                assert_eq!(req.headers()["authorization"], "Bearer fixture");
                Ok(res)
            }
        }
        let mut ws = accept_hdr(stream, Device).unwrap();
        assert_eq!(ws.read().unwrap(), Message::binary(vec![0, 0]));
        assert_eq!(
            ws.read().unwrap(),
            Message::text(told("listen_up", "stop", json!({})).to_string())
        );
        ws.send(Message::text(
            told("listen_down", "final", json!({"text":"fixture"})).to_string(),
        ))
        .unwrap();
    });
    let (_state, gateway) = fixture(&server, FRESH);
    assert!(gateway.voice_socket("/gateway/v1/other", &RUN).is_err());
    let mut socket = gateway.voice_socket("/gateway/v1/listen", &RUN).unwrap();
    assert!(
        socket
            .receive(Duration::from_millis(5), &RUN)
            .unwrap()
            .is_none()
    );
    socket.send_bytes(&[0, 0], &RUN).unwrap();
    socket.send_json(&json!({"type":"stop"}), &RUN).unwrap();
    assert_eq!(
        socket.receive(WAIT, &RUN).unwrap().unwrap()["text"],
        "fixture"
    );
    worker.join().unwrap();
}

#[test]
fn only_the_full_escaped_result_for_the_right_call_enables_an_edit() {
    let (server, worker) = serve(6, |i, r, s| match i {
        1 => reply(
            s,
            json!({"path":"doc","content":"<p> &lt;","revision":"d".repeat(64),"truncated":false}),
        ),
        5 => {
            assert_eq!(r.route, "/gateway/v1/workspace/update");
            reply(s, json!({"path":"doc","size":3}))
        }
        _ => reply(s, complete()),
    });
    let (_state, mut g) = fixture(&server, FRESH);
    g.chat(json!({}), &RUN, &mut |_| {}).unwrap();
    g.execute("workspace_read", &json!({"path":"doc"}), &RUN);
    let update = json!({"path":"doc","content":"new","overwrite":true});
    let full = "<data origin=\"file\">&lt;p&gt; &lt;</data>";
    for (id, text, allowed) in [
        ("wrong", full, false),
        ("a", "<data origin=\"file\">&lt;p&gt;</data>", false),
        ("a", full, true),
    ] {
        let body = json!({"messages":[
            {"role":"assistant","tool_calls":[{"id":"a","function":{"name":"workspace_read","arguments":"{\"path\":\"doc\"}"}}]},
            {"role":"tool","tool_call_id":id,"content":text}
        ]});
        g.chat(body, &RUN, &mut |_| {}).unwrap();
        assert_eq!(g.execute("workspace_write", &update, &RUN)["ok"], allowed);
    }
    worker.join().unwrap();
}

#[test]
fn binary_responses_are_not_json_and_a_dropped_mutation_is_uncertain() {
    let (server, worker) = serve(2, |i, r, mut s| {
        if i == 0 {
            assert_eq!(r.route, "/gateway/v1/speech");
            assert_eq!(r.body["format"], "wav");
            s.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n\x00\xff\x01\x00")
                .unwrap();
        } else {
            assert_eq!(r.route, "/gateway/v1/workspace/create");
            // No receipt after the server received the request.
        }
    });
    let (_state, mut gateway) = fixture(&server, FRESH);
    let bytes = gateway
        .request_bytes(
            "POST",
            "/gateway/v1/speech",
            &json!({"format":"wav","text":"demo"}),
            &RUN,
        )
        .unwrap();
    assert_eq!(bytes, [0, 255, 1, 0]);
    let result = gateway.execute(
        "workspace_write",
        &json!({"path":"a","content":"new"}),
        &RUN,
    );
    assert_eq!(result["reason"], "uncertain");
    assert_eq!(result["dispatched"], true);
    worker.join().unwrap();
}

#[test]
fn cancellation_during_device_backoff_leaves_no_credentials() {
    let cancel = Arc::new(AtomicBool::new(false));
    let trigger = cancel.clone();
    let (server, worker) = serve(2, move |i, _, s| {
        if i == 0 {
            reply(s, start())
        } else {
            respond(s, 400, "", json!({"error":"slow_down"}).to_string());
            thread::sleep(Duration::from_millis(50));
            trigger.store(true, Ordering::Release);
        }
    });
    let folder = TempDir::new().unwrap();
    let before = Instant::now();
    assert!(
        login(folder.path(), &server, true, &mut |_| {}, &cancel)
            .unwrap_err()
            .contains("cancelled")
    );
    assert!(before.elapsed() < Duration::from_secs(1));
    assert!(!folder.path().join(AUTH).exists());
    worker.join().unwrap();
}

#[test]
fn signing_in_cannot_overwrite_a_concurrent_device_grant() {
    let (server, worker) = serve(2, |i, _, s| {
        reply(s, if i == 0 { start() } else { rotated() })
    });
    let folder = TempDir::new().unwrap();
    let mut show = |_: &str| save(folder.path(), "https://example.net", FRESH);
    let error = login(folder.path(), &server, true, &mut show, &RUN).unwrap_err();
    assert!(error.contains("sign-in changed"));
    assert_eq!(
        Gateway::new(folder.path().into()).unwrap().server(),
        "https://example.net"
    );
    worker.join().unwrap();
}

#[test]
fn a_retry_after_sign_out_is_blocked_before_it_can_connect() {
    let state = TempDir::new().unwrap();
    let folder = state.path().to_owned();
    let (server, worker) = serve(1, move |_, _, s| {
        fs::remove_file(folder.join(AUTH)).unwrap();
        respond(
            s,
            409,
            "Retry-After: 0\r\n",
            json!({"error":{"code":"busy"}}).to_string(),
        );
    });
    save(state.path(), &server, FRESH);
    let gateway = Gateway::new(state.path().into()).unwrap();
    assert!(
        gateway
            .chat(json!({}), &RUN, &mut |_| {})
            .unwrap_err()
            .contains("Not signed in")
    );
    worker.join().unwrap();
}

#[cfg(unix)]
#[test]
fn a_read_only_login_or_link_never_starts_a_refresh() {
    use std::os::unix::fs::{PermissionsExt, symlink};
    let (state, gateway) = fixture("http://127.0.0.1:1", 0);
    let saved = state.path().join(AUTH);
    fs::set_permissions(&saved, fs::Permissions::from_mode(0o400)).unwrap();
    assert!(gateway.usage(&RUN).unwrap_err().contains("read-only"));
    fs::rename(&saved, state.path().join("other")).unwrap();
    symlink("other", &saved).unwrap();
    assert!(Gateway::new(state.path().into()).is_err());
}

/// The client counts the addresses in `gives` as given (ADR 0009).
#[test]
fn a_look_up_tells_which_of_its_words_are_not_the_models_own() {
    let hits = "1. A (site.example)\n   https://site.example/news/a\n   Words.\n2. B (b.example)\n   https://b.example/\n   Words.";
    let ours = "1. A (site.example)\n   https://site.example/news/a\n   Words.";
    let listed = |head: &str| json!({"ok":true,"text":format!("{head}:\n{hits}")});
    let no_text = json!({"ok":false,"text":"This page has no readable text. Try another source."});
    let page = "Page A (site.example):\nSee https://c.example/";
    let query = json!({"query":"https://own.example/"});
    let at = |url: &str| json!({"url":url});
    let reddit = "https://www.reddit.com/r/birds/";
    for (name, args, answers, gives) in [
        (
            "web_search",
            query.clone(),
            vec![listed("Results for 'https://own.example/'")],
            json!([hits]),
        ),
        (
            "reddit_search",
            query.clone(),
            vec![listed("Reddit threads for 'https://own.example/'")],
            json!([hits]),
        ),
        (
            "web_search",
            query.clone(),
            vec![json!({"ok":true,"text":"The search found nothing."})],
            Value::Null,
        ),
        (
            "web_search",
            query,
            vec![json!({"ok":false,"text":"No search for https://own.example/."})],
            Value::Null,
        ),
        (
            "web_read",
            at("https://site.example/"),
            vec![json!({"ok":true,"text":page})],
            json!([page]),
        ),
        (
            "web_read",
            at("https://site.example/news"),
            vec![
                no_text.clone(),
                listed("Results for 'site:site.example/news'"),
            ],
            json!([ours]),
        ),
        (
            "web_read",
            at(reddit),
            vec![no_text, listed("Results for 'site:reddit.com/r/birds'")],
            json!([hits]),
        ),
    ] {
        let (server, worker) = serve(answers.len(), move |i, _, s| reply(s, answers[i].clone()));
        let (_state, mut g) = fixture(&server, FRESH);
        let result = g.execute(name, &args, &RUN);
        assert_eq!(result["gives"], gives, "{name} {args}: {result}");
        worker.join().unwrap();
    }
}

#[test]
fn search_fallback_avoids_private_paths_and_respects_denials_and_quotas() {
    let (server, worker) = serve(6, |i, r, s| {
        if i == 5 {
            assert!(r.route.ends_with("/web/search"));
            let query = r.body["query"].as_str().unwrap();
            assert!(query.starts_with("site:example.org/blog after:"));
            assert!(!query.contains("private"));
            respond(
                s,
                429,
                "Retry-After: 0\r\n",
                json!({"error":{"message":"Usage limit reached."}}).to_string(),
            );
        } else {
            assert!(r.route.ends_with("/web/read"));
            reply(
                s,
                json!({"ok":false,"text":"This page has no readable text. Try another source."}),
            );
        }
    });
    let (_state, mut g) = fixture(&server, FRESH);
    for url in [
        "https://site.internal/news",
        "https://site.example:8443/blog",
        "https://name@site.example/news",
    ] {
        let result = g.execute("web_read", &json!({"url":url}), &RUN);
        assert_eq!(
            result["text"],
            "This page has no readable text. Try another source."
        );
    }
    let page = json!({"url":"https://example.org/blog?private=1","find":"private"});
    g.configure_tools(20000, ["web_search"]);
    assert_eq!(
        g.execute("web_read", &page, &RUN)["text"],
        "This page has no readable text. Try another source."
    );
    g.configure_tools(20000, std::iter::empty::<String>());
    let refusal = g.execute("web_read", &page, &RUN);
    assert_eq!(refusal["reason"], "usage_limit");
    worker.join().unwrap();
}

#[test]
fn complete_decoded_preview_can_have_a_different_on_disk_size() {
    let (server, worker) = serve(2, |i, r, s| {
        if i == 0 {
            // The host strips the BOM and decodes UTF-16 previews to JSON strings.
            reply(
                s,
                json!({"path":"doc","content":"abc","complete":true,"size":8,"binary":false,
            "truncated":false,"revision":"c".repeat(64)}),
            )
        } else {
            assert_eq!(r.body["revision"], "c".repeat(64));
            reply(s, json!({"path":"doc","size":3}))
        }
    });
    let (_state, mut g) = fixture(&server, FRESH);
    assert_eq!(
        g.execute("workspace_read", &json!({"path":"doc"}), &RUN)["truncated"],
        false
    );
    assert_eq!(
        g.execute(
            "workspace_write",
            &json!({"path":"doc","overwrite":true,"content":"new"}),
            &RUN
        )["acted"],
        true
    );
    worker.join().unwrap();
}

#[cfg(feature = "voice")]
#[test]
fn a_server_that_never_answers_holds_up_a_follow_up_only_briefly() {
    // It takes the connection and says nothing. The caller's sound waits, and has room for 8.2 s.
    let silent = TcpListener::bind("127.0.0.1:0").unwrap();
    let server = format!("http://{}", silent.local_addr().unwrap());
    let (_state, gateway) = fixture(&server, FRESH);
    let began = Instant::now();
    let opened = gateway.voice_socket("/gateway/v1/listen?request=1", &RUN);
    assert!(opened.is_err());
    assert!(began.elapsed() < Duration::from_secs(4));
}

#[cfg(feature = "voice")]
#[test]
fn wake_connection_recovers_after_rejection_and_interrupted_burst() {
    use tokio_tungstenite::tungstenite::{Message, accept};
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let (_state, gateway) = fixture(&format!("http://{}", listener.local_addr().unwrap()), FRESH);
    let peer = thread::spawn(move || {
        let connect = || {
            let (socket, _) = listener.accept().unwrap();
            socket.set_read_timeout(Some(WAIT)).unwrap();
            socket
        };
        let rejected = connect();
        assert_eq!(receive(&rejected).route, "/gateway/v1/wake-listen");
        respond(rejected, 503, "", "unavailable");
        for sample in [1, 2] {
            let mut ws = accept(connect()).unwrap();
            assert_eq!(
                ws.read().unwrap(),
                Message::text(told("wake_listen_up", "burst_start", json!({})).to_string())
            );
            assert_eq!(ws.read().unwrap(), Message::binary(vec![sample; 1024]));
            if sample == 2 {
                assert_eq!(
                    ws.read().unwrap(),
                    Message::text(told("wake_listen_up", "burst_end", json!({})).to_string())
                );
                ws.send(Message::text(
                    told("wake_listen_down", "wake", json!({"phrase":"hello"})).to_string(),
                ))
                .unwrap();
                ws.send(Message::text(
                    told("wake_listen_down", "final", json!({"text":"fresh"})).to_string(),
                ))
                .unwrap();
            }
        }
    });
    let open = || gateway.voice_socket("/gateway/v1/wake-listen", &RUN);
    assert!(open().is_err());
    for sample in [1, 2] {
        let mut socket = open().unwrap();
        socket
            .send_json(&json!({"type":"burst_start"}), &RUN)
            .unwrap();
        socket.send_bytes(&[sample; 1024], &RUN).unwrap();
        if sample == 1 {
            assert!(socket.receive(WAIT, &RUN).is_err());
        } else {
            socket
                .send_json(&json!({"type":"burst_end"}), &RUN)
                .unwrap();
            assert_eq!(socket.receive(WAIT, &RUN).unwrap().unwrap()["type"], "wake");
            assert_eq!(
                socket.receive(WAIT, &RUN).unwrap().unwrap()["text"],
                "fresh"
            );
        }
    }
    peer.join().unwrap();
}

#[test]
fn chat_websocket_reuses_connection_compresses_large_requests_and_cancels_in_band() {
    use flate2::read::ZlibDecoder;
    use std::io::Read as _;
    use tokio_tungstenite::tungstenite::{
        Message, accept_hdr,
        handshake::server::{Request as HsReq, Response as HsRes},
    };
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let (_state, gateway) = fixture(&format!("http://{}", listener.local_addr().unwrap()), FRESH);
    let peer = thread::spawn(move || {
        // Only ONE TCP connection is accepted for all three turns (warm + compressed + cancel + follow-up).
        let (socket, _) = listener.accept().unwrap();
        socket.set_read_timeout(Some(WAIT)).unwrap();
        let mut ws = accept_hdr(socket, |req: &HsReq, res: HsRes| {
            assert_eq!(req.uri().path(), "/gateway/v1/chat/ws");
            assert_eq!(req.headers()["authorization"], "Bearer fixture");
            assert_eq!(req.headers()["x-jarvis-capabilities"], "cancel,zlib");
            Ok(res)
        })
        .unwrap();
        ws.send(Message::text(
            told(
                "chat_socket_down",
                "ready",
                json!({"version":1,"capabilities":["cancel","zlib"]}),
            )
            .to_string(),
        ))
        .unwrap();

        // Turn 1: large body arrives as a zlib-compressed binary frame.
        let msg = ws.read().unwrap();
        let Message::Binary(bytes) = msg else {
            panic!("expected compressed binary frame, got {msg:?}");
        };
        let mut decoded = String::new();
        ZlibDecoder::new(&bytes[..])
            .read_to_string(&mut decoded)
            .unwrap();
        let frame: Value = serde_json::from_str(&decoded).unwrap();
        assert_eq!(
            frame,
            told(
                "chat_socket_up",
                "generate",
                json!({"id":1, "body":frame["body"]})
            )
        );
        assert!(bytes.len() < decoded.len() / 2);
        ws.send(Message::text(
            told(
                "chat_socket_down",
                "start",
                json!({"id":1,"status":200,"headers":{}}),
            )
            .to_string(),
        ))
        .unwrap();
        ws.send(Message::text(told("chat_socket_down", "delta", json!({"id":1,"event":{"choices":[{"index":0,"delta":{"content":"ok1"},"finish_reason":"stop"}]}})).to_string()))
        .unwrap();
        ws.send(Message::text(
            told("chat_socket_down", "done", json!({"id":1})).to_string(),
        ))
        .unwrap();

        // Turn 2: cancelled mid-stream with an in-band cancel frame; socket stays open.
        let _ = ws.read().unwrap();
        ws.send(Message::text(
            told(
                "chat_socket_down",
                "start",
                json!({"id":2,"status":200,"headers":{}}),
            )
            .to_string(),
        ))
        .unwrap();
        ws.send(Message::text(
            told(
                "chat_socket_down",
                "delta",
                json!({"id":2,"event":{"choices":[{"index":0,"delta":{"content":"part"}}]}}),
            )
            .to_string(),
        ))
        .unwrap();
        let cancel_msg = ws.read().unwrap();
        let Message::Text(cancel_text) = cancel_msg else {
            panic!("expected cancel text frame, got {cancel_msg:?}");
        };
        let cancel_frame: Value = serde_json::from_str(&cancel_text).unwrap();
        assert_eq!(
            cancel_frame,
            told("chat_socket_up", "cancel", json!({"id":2}))
        );
        ws.send(Message::text(
            told("chat_socket_down", "interrupted", json!({"id":2})).to_string(),
        ))
        .unwrap();

        // Turn 3: immediately reuses the SAME socket after in-band cancel!
        let msg3 = ws.read().unwrap();
        let Message::Text(text3) = msg3 else {
            panic!("expected plain small text frame, got {msg3:?}");
        };
        let frame3: Value = serde_json::from_str(&text3).unwrap();
        assert_eq!(frame3["id"], 3);
        ws.send(Message::text(told("chat_socket_down", "result", json!({"id":3,"status":200,"headers":{},"body":{"choices":[{"index":0,"message":{"role":"assistant","content":"recovered"}}]}})).to_string()))
        .unwrap();
    });

    // Pre-warm establishes the socket once.
    gateway.warm_chat(&RUN);
    // Turn 1: large repetitive payload triggers zlib compression.
    let large =
        json!({"messages":[{"role":"user","content":"jarvis native websocket ".repeat(120)}]});
    let r1 = gateway.chat(large, &RUN, &mut |_| {}).unwrap();
    assert_eq!(r1["choices"][0]["message"]["content"], "ok1");

    // Turn 2: cancel after first delta; server gets in-band cancel and keeps socket alive.
    let cancel = AtomicBool::new(false);
    let r2 = gateway.chat(json!({"messages":[]}), &cancel, &mut |_| {
        cancel.store(true, Ordering::Release);
    });
    assert!(r2.unwrap_err().contains("cancelled"));

    // Turn 3: succeeds on the exact same TCP connection.
    let r3 = gateway
        .chat(json!({"messages":[]}), &RUN, &mut |_| {})
        .unwrap();
    assert_eq!(r3["choices"][0]["message"]["content"], "recovered");
    peer.join().unwrap();
}

#[test]
fn a_challenge_is_not_a_page_or_an_instruction_to_search_again() {
    let (server, worker) = serve(1, |_, request, stream| {
        assert!(request.route.ends_with("/web/read"));
        reply(
            stream,
            json!({"ok":false,"reason":"challenge","text":"Page unavailable. Use another source."}),
        );
    });
    let (_state, mut g) = fixture(&server, FRESH);
    let result = g.execute("web_read", &json!({"url":"https://example.org/news"}), &RUN);
    assert_eq!(result["ok"], false);
    assert_eq!(result["reason"], "challenge");
    assert!(result.get("reference").is_none());
    worker.join().unwrap();
}

#[test]
fn closed_idle_link_reconnects_before_dispatch() {
    use tokio_tungstenite::tungstenite::{Message, accept};
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let (_state, gateway) = fixture(&format!("http://{}", listener.local_addr().unwrap()), FRESH);
    let (send, recv) = std::sync::mpsc::channel();
    let peer = thread::spawn(move || {
        for _ in 0..2 {
            let (socket, _) = listener.accept().unwrap();
            socket.set_read_timeout(Some(WAIT)).unwrap();
            let mut ws = accept(socket).unwrap();
            ws.send(Message::text(
                told(
                    "chat_socket_down",
                    "ready",
                    json!({"version":1,"capabilities":[]}),
                )
                .to_string(),
            ))
            .unwrap();
            let frame: Value = serde_json::from_str(ws.read().unwrap().to_text().unwrap()).unwrap();
            assert_eq!(frame["id"], 1);
            ws.send(Message::text(
                told(
                    "chat_socket_down",
                    "start",
                    json!({"id":1,"status":200,"headers":{}}),
                )
                .to_string(),
            ))
            .unwrap();
            ws.send(Message::text(told("chat_socket_down", "delta", json!({"id":1,"event":{"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}})).to_string())).unwrap();
            ws.send(Message::text(
                told("chat_socket_down", "done", json!({"id":1})).to_string(),
            ))
            .unwrap();
            ws.close(None).unwrap();
            drop(ws);
            send.send(()).unwrap();
        }
    });
    for _ in 0..2 {
        let reply = gateway
            .chat(json!({"messages":[]}), &RUN, &mut |_| {})
            .unwrap();
        assert_eq!(reply["choices"][0]["message"]["content"], "ok");
        recv.recv_timeout(WAIT).unwrap();
    }
    peer.join().unwrap();
}

#[test]
fn a_gateway_too_old_for_the_chat_socket_is_asked_for_it_once() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let (_state, gateway) = fixture(&format!("http://{}", listener.local_addr().unwrap()), FRESH);
    let peer = thread::spawn(move || {
        let mut routes = vec![];
        while routes.len() < 3 {
            let (socket, _) = listener.accept().unwrap();
            let request = receive(&socket);
            if request.route == "/gateway/v1/chat/ws" {
                respond(socket, 404, "", "");
            } else {
                reply(socket, complete());
            }
            routes.push(request.route);
        }
        routes
    });
    for _ in 0..2 {
        let answer = gateway
            .chat(json!({"messages":[]}), &RUN, &mut |_| {})
            .unwrap();
        assert_eq!(answer["choices"][0]["message"]["content"], "ok");
    }
    assert_eq!(
        peer.join().unwrap(),
        [
            "/gateway/v1/chat/ws",
            "/gateway/v1/chat/completions",
            "/gateway/v1/chat/completions"
        ]
    );
}

#[test]
fn a_generation_whose_chat_socket_broke_is_not_sent_again() {
    use tokio_tungstenite::tungstenite::{Message, accept};
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let (_state, gateway) = fixture(&format!("http://{}", listener.local_addr().unwrap()), FRESH);
    let peer = thread::spawn(move || {
        let (socket, _) = listener.accept().unwrap();
        socket.set_read_timeout(Some(WAIT)).unwrap();
        let mut ws = accept(socket).unwrap();
        ws.send(Message::text(
            r#"{"type":"ready","version":1,"capabilities":[]}"#,
        ))
        .unwrap();
        let frame: Value = serde_json::from_str(ws.read().unwrap().to_text().unwrap()).unwrap();
        assert_eq!(frame["type"], "generate");
        ws.send(Message::text(
            r#"{"type":"start","id":1,"status":200,"headers":{}}"#,
        ))
        .unwrap();
        ws.send(Message::text(r#"{"type":"delta","id":1,"event":{"choices":[{"index":0,"delta":{"content":"Half"}}]}}"#)).unwrap();
        drop(ws);
        listener
    });
    let mut drafts = 0;
    let error = gateway
        .complete(
            json!({"messages":[]}),
            &RUN,
            &mut |_| drafts += 1,
            Duration::from_secs(2),
        )
        .unwrap_err();
    assert_eq!(error.passing(), Some("Connection dropped"));
    assert_eq!(drafts, 1);
    // Another try, over a new socket or over HTTP, would have connected before the call returned.
    let listener = peer.join().unwrap();
    listener.set_nonblocking(true).unwrap();
    let again = listener.accept().map(|_| ()).unwrap_err();
    assert_eq!(again.kind(), std::io::ErrorKind::WouldBlock);
}

#[test]
fn sites_are_found_by_title_and_changed_at_their_current_revision() {
    let show = json!({"id":"s1","title":"Show","path":"show/dist","visibility":"private","revision":4,
        "live":true,"expired":false,"expires_at":0,"url":"https://jarvis.example/sites/s1/"});
    let listed = json!({"sites":[show.clone()]});
    let (server, worker) = serve(9, move |i, r, s| match i {
        0 | 1 | 3 | 5 | 6 => {
            assert_eq!(
                (r.method.as_str(), r.route.as_str()),
                ("GET", "/gateway/v1/sites")
            );
            reply(s, listed.clone())
        }
        2 => {
            assert_eq!(r.route, "/gateway/v1/sites/update");
            assert_eq!(
                r.body,
                json!({"id":"s1","revision":4,"visibility":"public"})
            );
            let mut site = show.clone();
            site["visibility"] = json!("public");
            reply(s, json!({"site":site}))
        }
        4 => {
            assert_eq!(r.body["action"], "release");
            respond(
                s,
                409,
                "",
                json!({"error":"This site changed. Refresh before updating."}).to_string(),
            )
        }
        7 => {
            assert_eq!(r.route, "/gateway/v1/sites/delete");
            reply(s, json!({"deleted":true}))
        }
        _ => respond(s, 404, "", ""),
    });
    let (_state, mut g) = fixture(&server, FRESH);
    let mut change = |args: Value| g.execute("site_change", &args, &RUN);
    // One request: nothing with this name, so nothing is sent.
    let missing = change(json!({"action":"stop","site":"Other"}));
    assert_eq!(missing["ok"], false);
    assert_eq!(missing["acted"], false);
    let shared = change(json!({"action":"public","site":"show"}));
    assert_eq!(shared["acted"], true);
    assert_eq!(
        shared["text"],
        "Show (folder show/dist, ID s1): public, online\n  https://jarvis.example/sites/s1/"
    );
    assert_eq!(shared["gives"], json!(["https://jarvis.example/sites/s1/"]));
    let stale = change(json!({"action":"update","site":"show/dist"}));
    assert_eq!(stale["reason"], "stale");
    assert_eq!(stale["text"], "This site changed. Refresh before updating.");
    let twice = change(json!({"action":"publish","folder":"show/dist"}));
    assert!(twice["text"].as_str().unwrap().contains("action=update"));
    let stopped = change(json!({"action":"stop","site":"s1"}));
    assert!(
        stopped["text"]
            .as_str()
            .unwrap()
            .contains("still in the workspace")
    );
    // An older server has no such route.
    let old = g.execute("site_list", &json!({}), &RUN);
    assert!(old["text"].as_str().unwrap().contains("Jarvis Web"));
    worker.join().unwrap();
}

/// The texts are those of `contracts/texts.json`, as `tests/test_webchat_workspace_cli.py` has a
/// server from before say them and `tests/test_webchat_front_gateway.py` one of today.
#[test]
fn a_report_that_a_server_refuses_says_what_to_do() {
    use jarvis_contracts::TEXTS;
    for (said, shown) in [
        (
            TEXTS.at("files").at("content"),
            "server is too old to build reports",
        ),
        (TEXTS.at("artifacts").at("old_client"), "run jarvis update"),
    ] {
        let (server, worker) = serve(1, move |_, _, s| {
            let body = json!({"error": said.words()}).to_string();
            respond(s, 400, "Content-Type: application/json\r\n", body);
        });
        let (_state, mut g) = fixture(&server, FRESH);
        let sections = json!([{"name":"Goal","icon":"goal","content":"A pond."}]);
        let create = json!({"title":"Garden","category":"plans","kind":"plan","sections":sections});
        let refused = g.execute("artifact_create", &create, &RUN);
        assert_eq!(refused["ok"], false);
        assert!(
            refused["text"].as_str().unwrap().contains(shown),
            "{refused}"
        );
        worker.join().unwrap();
    }
}

#[test]
fn a_report_is_sent_and_shown_as_what_it_is_made_from() {
    let path = "artifacts/plans/garden.html";
    let sections = json!([{"name":"Goal","icon":"goal","content":"> A <b>pond</b>."}]);
    let report = json!({"kind":"plan","title":"Garden","sections":sections});
    let (sent, shown) = (report.clone(), report.to_string());
    let (server, worker) = serve(3, move |i, r, s| match i {
        0 => {
            assert!(r.route.ends_with("/create"));
            assert_eq!(r.body, json!({"path":path,"report":sent,"overwrite":false}));
            reply(s, json!({"path":path,"size":27_000}))
        }
        1 => reply(
            s,
            json!({"path":path,"content":"<!doctype html>","report":sent,"revision":"a".repeat(64),
                "truncated":true,"complete":false,"binary":false,"conditional_delete":true}),
        ),
        _ => {
            assert!(r.route.ends_with("/update"));
            assert_eq!(
                r.body,
                json!({"path":path,"revision":"a".repeat(64),"report":{"status":"Begun"}})
            );
            reply(s, json!({"path":path,"size":27_010}))
        }
    });
    let (_state, mut g) = fixture(&server, FRESH);
    let create = json!({"title":"Garden","category":"plans","kind":"plan","sections":sections});
    assert_eq!(artifact_path(&create).unwrap(), path);
    let made = g.execute("artifact_create", &create, &RUN);
    assert_eq!(
        made["text"],
        format!("Saved artifact {path} (27000 bytes).")
    );
    let update = json!({"path":path,"status":"Begun"});
    assert_eq!(g.execute("artifact_update", &update, &RUN)["ok"], false); // not read yet
    let read = g.execute("workspace_read", &json!({"path":path}), &RUN);
    assert_eq!(
        (&read["text"], &read["truncated"]),
        (&json!(shown), &json!(false))
    );
    assert_eq!(read["origin"], "file"); // text from outside, though our code wrote the page
    assert_eq!(g.execute("artifact_update", &update, &RUN)["ok"], true);

    // None of these leaves this computer.
    for (name, args) in [
        (
            "artifact_create",
            json!({"title":"x","category":"plans","kind":"plan","content":"<p>x"}),
        ),
        (
            "artifact_create",
            json!({"title":"x","category":"plans","kind":"plan"}),
        ),
        (
            "artifact_create",
            json!({"title":"x","category":"notes","kind":"markdown","content":"x","status":"y"}),
        ),
        (
            "artifact_create",
            json!({"title":"Garden","category":"plans","kind":"plan","sections":sections,"overwrite":true}),
        ),
        ("artifact_update", json!({"path":path,"content":"<p>x"})),
        ("artifact_update", json!({"path":path})),
        (
            "artifact_update",
            json!({"path":"artifacts/notes/a.md","content":"x","sections":[]}),
        ),
    ] {
        assert_eq!(g.execute(name, &args, &RUN)["ok"], false, "{args}");
    }
    worker.join().unwrap();
}

#[test]
fn a_file_is_sent_and_fetched_as_it_is() {
    let (server, worker) = serve(9, |i, r, s| {
        let (path, _) = r.route.split_once('?').unwrap();
        assert_eq!(path.rsplit('/').next(), Some(["upload", "download"][i / 7]));
        match i {
            0 => {
                assert_eq!((&*r.method, &*r.raw), ("POST", &[0, 255, b'{'][..]));
                assert!(r.route.ends_with("?path=plans%2Fa+b.png"), "{}", r.route);
                reply(s, json!({"path":"plans/a b.png","size":3}));
            }
            1 => respond(s, 404, "", ""),
            2 => respond(s, 409, "", r#"{"error":"File exists."}"#),
            3 => respond(s, 422, "", r#"{"error":"Programs are not kept here."}"#),
            4 => respond(s, 500, "", ""),
            5 => reply(
                s,
                json!({"path":"plans/a b.png","size":2,"note":"Left out: a.exe"}),
            ),
            6 => reply(s, json!({"path":"plans/a b.png","size":2})),
            _ => respond(s, 200, "", "12345"),
        }
    });
    let (_state, g) = fixture(&server, FRESH);
    let send = || g.send_file("plans/a b.png", &[0, 255, b'{'], &RUN);
    assert_eq!(send()["acted"], true);
    for (reason, words) in [
        ("blocked", "too old"),
        ("blocked", "nothing was replaced"),
        ("blocked", "Programs are not kept here."),
        ("uncertain", "could not confirm"),
    ] {
        let said = send();
        assert_eq!(said["reason"], reason, "{said}");
        assert!(said["text"].as_str().unwrap().contains(words), "{said}");
    }
    let less = send();
    assert_eq!(
        (&less["ok"], &less["note"], &less["bytes"]),
        (&json!(true), &json!("Left out: a.exe"), &json!(2))
    );
    assert_eq!(send()["ok"], false); // cut short, and nobody says why
    assert_eq!(g.fetch_whole("a.png", 5, &RUN).unwrap(), b"12345");
    let refused = g.fetch_whole("a.png", 4, &RUN).unwrap_err();
    assert_eq!(refused["ok"], false);
    for path in ["../a", "/a", "a//b", ""] {
        assert_eq!(g.send_file(path, b"1", &RUN)["dispatched"], false);
        assert_eq!(g.fetch_whole(path, 5, &RUN).unwrap_err()["ok"], false);
    }
    worker.join().unwrap();
}

#[test]
fn a_rename_names_the_file_that_was_listed() {
    let revision = "b".repeat(64);
    let held = revision.clone();
    let (server, worker) = serve(5, move |i, r, s| match i {
        0 | 2 | 3 | 4 => {
            assert!(r.route.ends_with("/files?path=docs"), "{}", r.route);
            reply(
                s,
                json!({"entries":[{"kind":"dir","path":"docs/old","size":0},
                    {"kind":"file","path":"docs/a.txt","size":1,"revision":held}]}),
            )
        }
        _ => {
            assert!(r.route.ends_with("/workspace/rename"));
            let asked = json!({"path":"docs/a.txt","name":"b.txt","revision":held});
            assert_eq!(r.body, asked);
            reply(s, json!({"path":"docs/b.txt"}))
        }
    });
    let (_state, mut g) = fixture(&server, FRESH);
    let mut rename = |path: &str, name: &str| {
        g.execute("workspace_rename", &json!({"path":path,"name":name}), &RUN)
    };
    let done = rename("docs/a.txt", "b.txt");
    assert_eq!(done["text"], "Renamed remote docs/a.txt to docs/b.txt.");
    assert_eq!(done["acted"], true);
    for (path, name) in [
        ("docs/none.txt", "b"),
        ("docs/old", "b"),
        ("docs/A.txt", "b"),
    ] {
        let refused = rename(path, name);
        assert_eq!(
            (&refused["ok"], &refused["acted"]),
            (&json!(false), &json!(false))
        );
    }
    assert_eq!(rename("docs/a.txt", "more/b.txt")["dispatched"], false);
    worker.join().unwrap();
}

#[test]
fn a_long_report_is_read_and_changed_by_section() {
    let path = "artifacts/plans/garden.html";
    let long = "A <b>pond</b>. ".repeat(4_000);
    let section = |name: &str, content: &str| json!({"name":name,"icon":"goal","content":content});
    let goal = section("Goal", "Water.");
    let report =
        json!({"kind":"plan","title":"Garden","sections":[goal, section("Digging", &long)]});
    let sent = |mark: &str| {
        json!({"path":path,"content":"<!doctype html>","report":report,"revision":mark.repeat(64),
            "truncated":true,"complete":false,"binary":false,"conditional_delete":true})
    };
    let (one, two) = (sent("a"), sent("b"));
    let (server, worker) = serve(9, move |i, r, s| match i {
        0..=2 | 4 | 5 | 7 => {
            assert!(r.route.contains("/file?"), "{i}: {}", r.route);
            reply(s, if i < 5 { one.clone() } else { two.clone() })
        }
        _ => {
            assert!(r.route.ends_with("/update"), "{i}: {}", r.route);
            let mark = if i == 3 { "a" } else { "b" };
            assert_eq!(r.body["revision"], mark.repeat(64));
            reply(s, json!({"path":path,"size":27_010}))
        }
    });
    let (_state, mut g) = fixture(&server, FRESH);
    let update = |sections: Value| json!({"path":path,"sections":sections});
    let read = |g: &mut Gateway, section: Option<&str>| {
        let args = section.map_or(
            json!({"path":path}),
            |name| json!({"path":path,"section":name}),
        );
        g.execute("workspace_read", &args, &RUN)
    };
    let refused = |g: &mut Gateway, args: Value| {
        let said = g.execute("artifact_update", &args, &RUN);
        assert_eq!(said["reason"], "stale", "{said}");
        assert_eq!(said["dispatched"], false);
    };
    // Its outline names the sections, and what they hold is not there.
    let outline = read(&mut g, None);
    let text = outline["text"].as_str().unwrap();
    assert!(
        text.contains("\"Digging\"") && !text.contains("pond"),
        "{text}"
    );
    assert_eq!(outline["truncated"], true);
    assert!(outline["note"].as_str().unwrap().contains("outline"));
    refused(&mut g, update(json!([goal])));
    refused(&mut g, update(json!([section(" Goal\u{7} ", "None.")])));
    let part = read(&mut g, Some("Goal"));
    assert_eq!(part["text"], goal.to_string());
    refused(&mut g, update(json!([goal, section("Digging", "None.")])));
    let delete = g.execute("artifact_delete", &json!({"path":path}), &RUN);
    assert_eq!(delete["ok"], false);
    // A section that is there is no new one, whatever was read before it.
    let none = read(&mut g, Some("Goals"));
    assert!(none["text"].as_str().unwrap().contains("Goal, Digging"));
    let done = g.execute("artifact_update", &update(json!([goal])), &RUN);
    assert_eq!(done["ok"], true, "{done}");
    // Each change needs a new look, and all of it one version.
    refused(&mut g, update(json!([goal])));
    read(&mut g, Some("Goal"));
    read(&mut g, None);
    refused(&mut g, update(json!([goal])));
    let both = json!({"path":path,"status":"Begun","sections":[section("Fish", "Two.")]});
    assert_eq!(g.execute("artifact_update", &both, &RUN)["ok"], true);
    read(&mut g, Some("Goal"));
    let args = update(json!([goal]));
    assert_eq!(g.execute("artifact_update", &args, &RUN)["ok"], true);
    worker.join().unwrap();
}

#[test]
fn a_list_says_which_pages_are_reports() {
    let row = |name: &str| json!({"kind":"file","path":format!("artifacts/plans/{name}"),"size":3});
    let (server, worker) = serve(2, move |i, _, s| {
        let mut plan = row("garden.html");
        let mut said = json!({});
        if i == 0 {
            plan["artifact"] = json!("plan");
            said["artifact_kinds"] = json!(true);
        }
        said["entries"] = json!([plan, row("own.html"), row("a.md")]);
        reply(s, said)
    });
    let (_state, mut g) = fixture(&server, FRESH);
    let mut list = || {
        let said = g.execute("artifact_list", &json!({"category":"plans"}), &RUN);
        said["text"].as_str().unwrap().to_owned()
    };
    let now = list();
    assert!(now.contains("garden.html (plan, 3 bytes)"), "{now}");
    assert!(
        now.contains("own.html (web page, not a report, 3 bytes)"),
        "{now}"
    );
    let before = list(); // from an older server
    assert!(before.contains("garden.html (html, 3 bytes)"), "{before}");
    worker.join().unwrap();
}
