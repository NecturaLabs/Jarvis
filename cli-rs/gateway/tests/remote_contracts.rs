//! Signed HTTP calls after schema validation. The CLI owns validation and permissions.
use std::{
    fs,
    io::{BufRead, BufReader, ErrorKind, Read, Write},
    net::TcpListener,
    sync::{LazyLock, atomic::AtomicBool},
    thread,
    time::{Duration, Instant},
};

use jarvis_gateway::Gateway;
use serde_json::{Value, json};
use tempfile::TempDir;

static RUN: AtomicBool = AtomicBool::new(false);
static CATALOG: LazyLock<Value> =
    LazyLock::new(|| serde_json::from_str(jarvis_contracts::CATALOG).unwrap());

fn schema(name: &str, effect: bool, required: &[&str], properties: Value) {
    let tool = CATALOG["tools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|t| t["schema"]["function"]["name"] == name)
        .unwrap();
    assert_eq!(tool["effect"], effect, "{name}");
    let mut params = tool["schema"]["function"]["parameters"].clone();
    for field in params["properties"].as_object_mut().unwrap().values_mut() {
        field.as_object_mut().unwrap().remove("description");
    }
    if name == "web_search" {
        // The client opens the results itself. The server never sees this field.
        let fields = params["properties"].as_object_mut().unwrap();
        assert!(fields.remove("read").is_some());
    }
    let mut expected =
        json!({"type":"object","additionalProperties":false,"properties":properties});
    if !required.is_empty() {
        expected["required"] = json!(required);
    }
    assert_eq!(params, expected, "{name}");
}

fn fixture() -> (TempDir, Gateway, TcpListener) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let state = TempDir::new().unwrap();
    fs::write(
        state.path().join("tester-auth.json"),
        json!({
            "server":format!("http://{}",listener.local_addr().unwrap()),
            "access_token":"fixture","refresh_token":"unused","expires_at":9_999_999_999_u64
        })
        .to_string(),
    )
    .unwrap();
    let gateway = Gateway::new(state.path().into()).unwrap();
    (state, gateway, listener)
}

fn serve(listener: TcpListener, route: &str, body: Value, response: Value) {
    let timeout = Duration::from_secs(5);
    let start = Instant::now();
    let (mut socket, _) = loop {
        match listener.accept() {
            Ok(pair) => break pair,
            Err(e) if e.kind() == ErrorKind::WouldBlock && start.elapsed() < timeout => {
                thread::sleep(Duration::from_millis(1))
            }
            Err(e) => panic!("Missing {route} request: {e}"),
        }
    };
    drop(listener);
    socket.set_nonblocking(false).unwrap();
    socket.set_read_timeout(Some(timeout)).unwrap();
    let mut reader = BufReader::new(&socket);
    let mut lines = (&mut reader).lines();
    assert_eq!(
        lines.next().unwrap().unwrap(),
        format!("POST {route} HTTP/1.1")
    );
    let mut signed = false;
    let mut size = None;
    for line in lines {
        let header = line.unwrap();
        if header.is_empty() {
            break;
        }
        let (key, value) = header.split_once(':').unwrap();
        if key.eq_ignore_ascii_case("authorization") {
            signed = value.trim() == "Bearer fixture";
        } else if key.eq_ignore_ascii_case("content-length") {
            size = Some(value.trim().parse::<usize>().unwrap());
        }
    }
    assert!(signed);
    let mut raw = vec![0; size.unwrap()];
    reader.read_exact(&mut raw).unwrap();
    assert_eq!(serde_json::from_slice::<Value>(&raw).unwrap(), body);
    let text = response.to_string();
    let status = if response["error"].is_null() {
        "200 OK"
    } else {
        "403 Forbidden"
    };
    write!(socket, "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}", text.len()).unwrap();
}

fn exchange(name: &str, args: &Value, route: &str, body: Value, response: Value) -> Value {
    let (_state, mut gateway, listener) = fixture();
    thread::scope(|scope| {
        let peer = scope.spawn(|| serve(listener, route, body, response));
        let result = gateway.execute(name, args, &RUN);
        peer.join().unwrap();
        result
    })
}

fn search(name: &str, route: &str, args: Value, ok: bool, text: &str) {
    let result = exchange(
        name,
        &args,
        route,
        args.clone(),
        json!({"ok":ok,"text":text}),
    );
    let mut expected = json!({"ok":ok,"text":text,"origin":"web","acted":false,
        "dispatched":true,"reason":if ok {""} else {"failed"}});
    if ok {
        // Without the line that repeats the words of the search.
        let (_, hits) = text.split_once(":\n").unwrap();
        expected["gives"] = json!([hits]);
    }
    assert_eq!(result, expected);
}

#[test]
fn web_search_preserves_only_returned_sources_and_refusal() {
    schema(
        "web_search",
        false,
        &["query"],
        json!({
            "query":{"type":"string","minLength":1,"maxLength":200},
            "count":{"type":"integer","minimum":1,"maximum":8}
        }),
    );
    let route = "/gateway/v1/web/search";
    search(
        "web_search",
        route,
        json!({"query":"snow & ice","count":8}),
        true,
        "Results for 'snow & ice':\n1. Snow\n   https://example.org/snow\n   Flakes\n2. Ice\n   https://example.org/ice\n   Crystals",
    );
    search(
        "web_search",
        route,
        json!({"query":"ice"}),
        false,
        "Search is unavailable right now. Use any results already retrieved.",
    );
}

#[test]
fn reddit_search_preserves_scope_and_post_ids_and_obeys_denial() {
    schema(
        "reddit_search",
        false,
        &["query"],
        json!({
            "query":{"type":"string","minLength":1,"maxLength":200},
            "count":{"type":"integer","minimum":1,"maximum":8},
            "subreddit":{"type":"string","pattern":"(?:r/)?[a-zA-Z0-9_]{2,21}","maxLength":23}
        }),
    );
    let args = json!({"query":"sprouts","subreddit":"r/Garden_2","count":2});
    search(
        "reddit_search",
        "/gateway/v1/reddit/search",
        args.clone(),
        true,
        "Reddit threads for 'sprouts':\n1. r/Garden_2: Seeds [post_id abc123]\n2. r/Garden_2: Shoots [post_id def456]",
    );
    let (_state, mut gateway, listener) = fixture();
    gateway.configure_tools(20000, ["reddit_search"]);
    let denied = gateway.execute("reddit_search", &args, &RUN);
    assert_eq!(denied["reason"], "tool_disabled");
    assert_eq!(denied["origin"], "web");
    assert_eq!(denied["dispatched"], false);
    assert_eq!(listener.accept().unwrap_err().kind(), ErrorKind::WouldBlock);
}

fn spotify(name: &str, args: Value, text: &str, acted: bool) {
    let result = exchange(
        name,
        &args,
        "/gateway/v1/spotify/action",
        json!({"op":name,"args":args}),
        json!({"ok":true,"text":text,"origin":"spotify"}),
    );
    assert_eq!(
        result,
        json!({"ok":true,"text":text,"origin":"spotify","acted":acted,
        "dispatched":true,"reason":""})
    );
}

#[test]
fn play_preserves_selection_and_ownership() {
    schema(
        "spotify_play",
        true,
        &["kind"],
        json!({
            "kind":{"type":"string","enum":["track","album","artist","playlist","genre","liked"]},
            "query":{"type":"string","minLength":1,"maxLength":120},
            "artist":{"type":"string","maxLength":120},"mine":{"type":"boolean"}
        }),
    );
    for args in [
        json!({"kind":"track","query":"A","artist":"B"}),
        json!({"kind":"album","query":"C","artist":"D"}),
        json!({"kind":"artist","query":"E"}),
        json!({"kind":"playlist","query":"F","mine":true}),
        json!({"kind":"playlist","query":"G","mine":false}),
        json!({"kind":"genre","query":"jazz"}),
        json!({"kind":"liked"}),
    ] {
        spotify("spotify_play", args, "Playing", true);
    }
}

#[test]
fn seek_keeps_absolute_and_relative_seconds() {
    schema(
        "spotify_seek",
        true,
        &[],
        json!({
            "to_s":{"type":"integer","minimum":0,"maximum":21600},
            "by_s":{"type":"integer","minimum":-3600,"maximum":3600}
        }),
    );
    for args in [
        json!({"to_s":0}),
        json!({"to_s":21600}),
        json!({"by_s":-3600}),
        json!({"by_s":3600}),
    ] {
        spotify("spotify_seek", args, "Position changed", true);
    }
}

#[test]
fn volume_distinguishes_percent_from_signed_delta() {
    schema(
        "spotify_set_volume",
        true,
        &["percent"],
        json!({"percent":{"type":"integer","minimum":0,"maximum":100}}),
    );
    schema(
        "spotify_change_volume",
        true,
        &["delta"],
        json!({"delta":{"type":"integer","minimum":-100,"maximum":100}}),
    );
    for percent in [0, 100] {
        spotify(
            "spotify_set_volume",
            json!({"percent":percent}),
            "Volume set",
            true,
        );
    }
    for delta in [-100, 100] {
        spotify(
            "spotify_change_volume",
            json!({"delta":delta}),
            "Volume changed",
            true,
        );
    }
}

#[test]
fn order_preserves_shuffle_and_repeat_modes() {
    schema(
        "spotify_shuffle",
        true,
        &["on"],
        json!({"on":{"type":"boolean"}}),
    );
    schema(
        "spotify_repeat",
        true,
        &["mode"],
        json!({"mode":{"type":"string","enum":["off","track","context"]}}),
    );
    for on in [true, false] {
        spotify("spotify_shuffle", json!({"on":on}), "Shuffle set", true);
    }
    for mode in ["off", "track", "context"] {
        spotify("spotify_repeat", json!({"mode":mode}), "Repeat set", true);
    }
}

#[test]
fn queue_preserves_options_and_like_targets_current_track() {
    schema(
        "spotify_queue",
        true,
        &["query"],
        json!({
            "query":{"type":"string","minLength":1,"maxLength":120},
            "artist":{"type":"string","maxLength":120},
            "count":{"type":"integer","minimum":1,"maximum":10},"random_order":{"type":"boolean"}
        }),
    );
    schema("spotify_like", true, &[], json!({}));
    spotify(
        "spotify_queue",
        json!({"query":"A","artist":"B","count":10,"random_order":true}),
        "Queued",
        true,
    );
    spotify("spotify_like", json!({}), "Saved", true);
}

#[test]
fn playlists_and_playback_detail_are_read_only() {
    schema("spotify_playlists", false, &[], json!({}));
    schema(
        "spotify_now_playing",
        false,
        &[],
        json!({"more":{"type":"boolean"}}),
    );
    spotify("spotify_playlists", json!({}), "Mix (3 tracks)", false);
    spotify("spotify_now_playing", json!({}), "A by B", false);
    spotify(
        "spotify_now_playing",
        json!({"more":true}),
        "A by B\nDevice: Desk\nQueue: C\nVolume: 35%",
        false,
    );
}

#[test]
fn a_request_of_callers_says_so_and_what_is_not_theirs_is_never_sent() {
    let (_state, mut gateway, listener) = fixture();
    gateway.serve_callers();
    for (name, args) in [
        ("spotify_like", json!({})),
        ("spotify_set_volume", json!({"percent":100})),
        ("spotify_play", json!({"kind":"liked"})),
        ("spotify_now_playing", json!({"more":true})),
        ("spotify_resume", json!({"device":"Kitchen"})),
        ("artifact_list", json!({})),
        ("workspace_read", json!({"path":"notes.md"})),
        ("site_list", json!({})),
    ] {
        let result = gateway.execute(name, &args, &RUN);
        assert_eq!(result["reason"], "tool_disabled", "{name}");
        assert_eq!(result["dispatched"], false, "{name}");
    }
    assert_eq!(listener.accept().unwrap_err().kind(), ErrorKind::WouldBlock);
    let args = json!({"kind":"artist","query":"A"});
    let body = json!({"op":"spotify_play","args":args,"callers":true});
    let reply = json!({"ok":true,"text":"Playing A.","origin":"spotify"});
    let result = thread::scope(|scope| {
        scope.spawn(|| serve(listener, "/gateway/v1/spotify/action", body, reply));
        gateway.execute("spotify_play", &args, &RUN)
    });
    assert_eq!(result["acted"], true);
}

#[test]
fn each_look_up_of_callers_says_so() {
    let url = "https://example.com/a";
    for (name, args, route) in [
        (
            "web_search",
            json!({"query":"news"}),
            "/gateway/v1/web/search",
        ),
        ("web_read", json!({"url":url}), "/gateway/v1/web/read"),
        (
            "reddit_search",
            json!({"query":"news"}),
            "/gateway/v1/reddit/search",
        ),
        (
            "reddit_read",
            json!({"post_id":"abc"}),
            "/gateway/v1/reddit/read",
        ),
        // A page that a search opens by itself.
        ("", json!({"url":url,"find":"news"}), "/gateway/v1/web/read"),
    ] {
        for for_callers in [false, true] {
            let (_state, mut gateway, listener) = fixture();
            let mut body = args.clone();
            if for_callers {
                gateway.serve_callers();
                body["callers"] = json!(true);
            }
            let found = json!({"ok":true,"text":"Something."});
            thread::scope(|scope| {
                let peer = scope.spawn(|| serve(listener, route, body, found));
                if name.is_empty() {
                    let listed = format!("1. News\n   {url}\n   Words.");
                    let pages = gateway.read_results(&listed, "news", 1, &RUN);
                    assert_eq!(pages.len(), 1);
                } else {
                    assert_eq!(gateway.execute(name, &args, &RUN)["ok"], true, "{name}");
                }
                peer.join().unwrap();
            });
        }
    }
}

#[test]
fn how_the_account_stands_is_told_to_the_user_and_not_to_callers() {
    let words = "This account is paused.";
    for for_callers in [false, true] {
        for (name, args, route) in [
            (
                "web_search",
                json!({"query":"news"}),
                "/gateway/v1/web/search",
            ),
            ("spotify_playlists", json!({}), "/gateway/v1/spotify/action"),
        ] {
            let (_state, mut gateway, listener) = fixture();
            let mut body = args.clone();
            if name.starts_with("spotify_") {
                body = json!({"op":name,"args":args});
            }
            if for_callers {
                body["callers"] = json!(true);
                gateway.serve_callers();
            }
            let refusal = json!({"error":{"code":"paused","message":words}});
            let result = thread::scope(|scope| {
                scope.spawn(|| serve(listener, route, body, refusal));
                gateway.execute(name, &args, &RUN)
            });
            assert_eq!(result["ok"], false, "{name}");
            let text = result["text"].as_str().unwrap();
            assert_eq!(text == words, !for_callers, "{name}: {text}");
            assert!(text == words || text.starts_with("That did not work right now."));
        }
    }
}

fn status(name: &str, args: Value, ok: bool, text: &str) {
    let result = exchange(
        name,
        &args,
        "/gateway/v1/spotify/action",
        json!({"op":name,"args":args}),
        json!({"ok":ok,"text":text,"origin":"tool_status"}),
    );
    assert_eq!(result["ok"], ok);
    assert_eq!(result["text"], text);
    assert_eq!(result["acted"], false);
    assert_eq!(result["origin"], "tool_status");
}

#[test]
fn failed_play_reports_gateway_status() {
    status(
        "spotify_play",
        json!({"kind":"liked"}),
        false,
        "No active device.",
    );
}

#[test]
fn empty_playlists_report_gateway_status() {
    status(
        "spotify_playlists",
        json!({}),
        true,
        "The owner has no playlists.",
    );
}
