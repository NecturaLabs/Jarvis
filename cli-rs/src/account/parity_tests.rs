use super::*;
use std::{
    fs,
    io::{BufRead, BufReader, Read},
    net::TcpListener,
    thread,
    time::{Duration, Instant},
};

const LINK: &str = "https://example.invalid/spotify/cli?ticket=temporary-fixture";

fn spotify(action: &str, route: &str, status: &str, response: Value) -> Result<Reply> {
    let home = tempfile::tempdir()?;
    let p = Profile {
        config: home.path().join("config"),
        state: home.path().join("state"),
        cache: home.path().join("cache"),
        settings: Default::default(),
    };
    let listener = TcpListener::bind("127.0.0.1:0")?;
    let grant = json!({
        "server":format!("http://{}",listener.local_addr()?),
        "access_token":"fixture","refresh_token":"test","expires_at":9000000000.0,"login_id":"fixed"
    });
    crate::profile::atomic(
        &p.state.join("tester-auth.json"),
        grant.to_string().as_bytes(),
    )?;
    let result = thread::scope(|scope| -> Result<_> {
        let client = scope.spawn(|| query(&p, "spotify", action, &AtomicBool::default()));
        listener.set_nonblocking(true)?;
        let deadline = Instant::now() + Duration::from_secs(5);
        let mut socket = loop {
            match listener.accept() {
                Ok((socket, _)) => break socket,
                Err(e)
                    if e.kind() == io::ErrorKind::WouldBlock
                        && Instant::now() < deadline
                        && !client.is_finished() =>
                {
                    thread::sleep(Duration::from_millis(5))
                }
                Err(e) => return Err(e.into()),
            }
        };
        socket.set_nonblocking(false)?;
        socket.set_read_timeout(Some(Duration::from_secs(5)))?;
        let mut reader = BufReader::new(&socket);
        let mut lines = (&mut reader).lines();
        let method = if route == "status" { "GET" } else { "POST" };
        assert_eq!(
            lines.next().unwrap()?,
            format!("{method} /gateway/v1/spotify/{route} HTTP/1.1")
        );
        let mut len = 0;
        for line in lines {
            let line = line?;
            if line.is_empty() {
                break;
            }
            if let Some(n) = line.to_lowercase().strip_prefix("content-length:") {
                len = n.trim().parse::<usize>()?;
            }
        }
        let mut body = vec![0; len];
        reader.read_exact(&mut body)?;
        assert_eq!(
            body,
            if method == "GET" {
                b"".as_slice()
            } else {
                b"{}"
            }
        );
        let data = response.to_string();
        write!(
            socket,
            "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{data}",
            data.len()
        )?;
        client.join().unwrap()
    });
    for entry in fs::read_dir(&p.state)? {
        let bytes = fs::read(entry?.path())?;
        assert!(!String::from_utf8_lossy(&bytes).contains("temporary-fixture"));
    }
    result
}

#[test]
fn spotify_denial_is_a_failed_check_without_a_private_link() -> Result<()> {
    for (action, route) in [
        ("status", "status"),
        ("login", "connect"),
        ("logout", "disconnect"),
    ] {
        let reply = spotify(
            action,
            route,
            "403 Forbidden",
            json!({"error":{"message":"Access denied."},"url":LINK}),
        )?;
        assert_eq!(reply.code, 1);
        assert!(!reply.err);
        assert_eq!(reply.human, "FAIL Access denied.");
        assert_eq!(reply.data, json!({"error":"Access denied."}));
    }
    let reply = spotify(
        "login",
        "connect",
        "403 Forbidden",
        json!({"error":{"message":format!("Access denied. {LINK}")}}),
    )?;
    assert_eq!(reply.code, 1);
    assert!(!reply.human.contains("temporary-fixture"));
    assert!(!reply.data.to_string().contains("temporary-fixture"));
    Ok(())
}

#[test]
fn spotify_linking_distinguishes_availability_from_linkage() -> Result<()> {
    for (configured, linked, line) in [
        (
            false,
            false,
            "note Spotify is not configured on this server.",
        ),
        (
            true,
            false,
            "FAIL Spotify not connected  -> run `jarvis spotify login`",
        ),
        (
            true,
            true,
            "ok   Spotify connected (shared with Jarvis Web)",
        ),
    ] {
        let reply = spotify(
            "status",
            "status",
            "200 OK",
            json!({"configured":configured,"linked":linked,"url":LINK}),
        )?;
        assert_eq!(reply.code, 0);
        assert_eq!(reply.data, json!({"configured":configured,"linked":linked}));
        assert_eq!(reply.human, line);
    }
    for (response, seconds) in [
        (json!({"url":LINK,"expires_in":300}), 300),
        (json!({"url":LINK}), 600),
    ] {
        let reply = spotify("login", "connect", "200 OK", response)?;
        assert_eq!(reply.code, 0);
        assert_eq!(reply.data, json!({"url":LINK,"expires_in":seconds}));
        assert_eq!(
            reply.human,
            format!(
                "Open this link to connect Spotify (valid for {} min):\n  {LINK}",
                seconds / 60
            )
        );
    }
    let reply = spotify(
        "logout",
        "disconnect",
        "200 OK",
        json!({"linked":false,"url":LINK}),
    )?;
    assert_eq!(reply.code, 0);
    assert_eq!(reply.data, json!({"disconnected":true,"linked":false}));
    assert_eq!(reply.human, "ok   Spotify disconnected");
    Ok(())
}
