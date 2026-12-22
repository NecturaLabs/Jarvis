use super::*;
use crate::tests::{png, project};
use std::{fs, net::TcpStream};

#[test]
fn only_proxy_requests_for_the_local_origin_get_assets() {
    let server = Server::http(("127.0.0.1", 0)).unwrap();
    let addr = server.server_addr().to_string();
    let origin = format!("http://{addr}");
    let files = Assets::from([
        ("index.html".into(), b"local page".to_vec()),
        ("a b.css".into(), b"css".to_vec()),
    ]);
    let counts = Mutex::new(Counts::default());
    let check = |method: &str, target: &str, host: &str| {
        let mut sock = TcpStream::connect(&addr).unwrap();
        sock.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        write!(sock,"{method} {target} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n").unwrap();
        let req = server
            .recv_timeout(Duration::from_secs(2))
            .unwrap()
            .unwrap();
        respond(req, &addr, &files, &counts).unwrap();
        let mut reply = String::new();
        sock.read_to_string(&mut reply).unwrap();
        reply
    };
    let page = check("GET", &format!("{origin}/"), &addr);
    assert!(page.ends_with("local page"));
    assert!(page.contains(CSP));
    assert!(CSP.contains("img-src 'self' data:") && CSP.contains("object-src 'none'"));
    assert!(check("GET", &format!("{origin}/a%20b.css?v=1"), &addr).ends_with("css"));
    for (target, host) in [
        ("/".into(), addr.as_str()),
        (format!("{origin}/"), "wrong"),
        (format!("{origin}.invalid/"), addr.as_str()),
        (format!("{origin}/missing.js"), addr.as_str()),
    ] {
        assert!(check("GET", &target, host).contains("404"));
    }
    for _ in 0..2 {
        assert!(check("POST", &format!("{origin}/_preview/blocked"), &addr).contains("204"));
    }
    let action = vec!["open".to_owned()];
    let result = observe(&action, &origin, &counts, |commands| {
        assert_eq!(commands[0], json!(["open", format!("{origin}/")]));
        assert_eq!(commands[2][0], "eval");
        assert!(commands[2][1].as_str().unwrap().contains("atRiskAnchors"));
        Ok(vec![
            json!({}),
            json!({"url":format!("{origin}/")}),
            json!({"result":{"width":320,"clipped":["long"]}}),
            json!({"snapshot":"button"}),
            json!({"errors":["missing"]}),
            json!({"messages":["loaded"]}),
        ])
    })
    .unwrap();
    assert_eq!(result["measurements"]["networkErrors"], 3);
    assert_eq!(result["measurements"]["clippedCount"], 1);
    assert_eq!(result["assets"], 2);
    assert_eq!(result["controls"], "button");
}

#[test]
fn a_board_of_cells_does_not_fill_the_answer() {
    let mut page = vec!["- grid \"Board\" [ref=e1]".to_owned()];
    page.extend((0..200).map(|n| format!("  - gridcell \"empty\" [ref=e{}]", n + 2)));
    page.push("- button \"New game\" [ref=e202]".into());
    page.push("- button \"Pause\" [ref=e203]".into());
    let short = compact(&page.join("\n"));
    assert_eq!(short.lines().count(), 16, "{short}");
    assert!(short.contains("… 188 more gridcell"), "{short}");
    assert!(short.ends_with("- button \"New game\" [ref=e202]\n- button \"Pause\" [ref=e203]"));
    // An ordinary form is untouched.
    let form = page[201..].join("\n");
    assert_eq!(compact(&form), form);
}

#[test]
fn a_changed_build_or_origin_never_releases_observations_or_pixels() {
    let temp = project();
    let root = temp.path().join("dist");
    let expected = files::manifest(&files::assets(&root, false, &AtomicBool::new(false)).unwrap());
    assert!(verified(&root, &expected).is_ok());
    fs::write(root.join("index.html"), "changed").unwrap();
    assert!(verified(&root, &expected).is_err());
    let origin = "http://127.0.0.1:3210";
    let file = temp.path().join("frame.png");
    for (suffix, ok) in [(".invalid/", false), ("/", true)] {
        let result = capture(&file, origin, |_| {
            fs::write(&file, png()).unwrap();
            Ok(vec![json!({}), json!({"url":format!("{origin}{suffix}")})])
        });
        assert_eq!(!result.is_empty(), ok);
        assert!(!file.exists());
    }
    let counts = Mutex::new(Counts::default());
    counts.lock().unwrap().served.insert("index.html".into());
    assert!(
        observe(&[], origin, &counts, |_| Ok(vec![
            json!({"url":"about:blank"}),
            json!({"result":{"clipped":[]}}),
            json!({"snapshot":"control"}),
            json!({}),
            json!({})
        ]))
        .is_err()
    );
}

#[test]
fn browser_batch_fails_on_missing_or_unsuccessful_results() {
    let browser = browser("http://127.0.0.1:1234");
    let args: Vec<_> = browser.get_args().collect();
    assert!(args.iter().any(|arg| *arg == "--no-webmcp"));
    assert!(args.iter().any(|arg| *arg == "<-loopback>"));
    assert!(FLAGS.contains("--mute-audio"));
    for (raw, ok) in [
        ("[]", false),
        (r#"[{"success":false,"result":{}}]"#, false),
        (r#"[{"success":true,"result":{"ok":true}}]"#, true),
    ] {
        let mut cmd = Command::new("/bin/sh");
        cmd.args(["-c", "printf '%s' \"$1\"", "fake", raw]);
        assert_eq!(batch(&mut cmd, vec![json!(["reload"])]).is_ok(), ok);
    }
}
