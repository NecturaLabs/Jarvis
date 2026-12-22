//! The worker has a private loopback, a read-only build and a disposable profile.
//! Only the fixed observation script ever goes to the browser's eval command.
use crate::{
    Result,
    files::{self, Assets, MIB},
    preview::CHROMIUM,
    process,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use percent_encoding::percent_decode_str;
use rustix::process::{Resource, Rlimit, setrlimit};
use serde_json::{Value, json};
use std::collections::HashSet;
use std::io::{self, BufRead, Read, Write};
use std::path::Path;
use std::process::Command;
use std::sync::{Arc, Mutex, atomic::AtomicBool};
use std::time::Duration;
use tiny_http::{Header, Method, Request, Response, Server};

const FAILED: &str = "Browser action failed.";
const CSP: &str = concat!(
    "sandbox allow-same-origin allow-scripts; ",
    "default-src 'self'; img-src 'self' data:; script-src 'self' 'unsafe-inline'; ",
    "style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; frame-src 'none'; ",
    "worker-src 'none'; form-action 'none'; frame-ancestors 'none'; connect-src 'self'; ",
    "report-uri /_preview/blocked"
);
const FLAGS: &str = concat!(
    "--mute-audio\n--disable-quic\n--disable-background-networking\n",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp\n--deny-permission-prompts\n",
    "--disable-extensions\n--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"
);

#[derive(Default)]
struct Counts {
    served: HashSet<String>,
    missing: HashSet<String>,
    blocked: usize,
}

fn respond(req: Request, address: &str, files: &Assets, counts: &Mutex<Counts>) -> Result<()> {
    let prefix = format!("http://{address}/");
    let path = req
        .url()
        .split('?')
        .next()
        .ok_or(FAILED)?
        .strip_prefix(&prefix);
    let mut hosts = req.headers().iter().filter(|h| h.field.equiv("Host"));
    let local = hosts.next().is_some_and(|h| h.value.as_str() == address)
        && hosts.next().is_none()
        && !req.headers().iter().any(|h| h.field.equiv("Upgrade"));
    if local && req.method() == &Method::Post && path == Some("_preview/blocked") {
        let mut counts = counts.lock().map_err(|_| FAILED)?;
        counts.blocked = (counts.blocked + 1).min(1024);
        drop(counts);
        return req.respond(Response::empty(204)).map_err(|_| FAILED);
    }
    if local
        && req.method() == &Method::Get
        && let Some(key) = path
        && let Ok(name) = percent_decode_str(key).decode_utf8()
    {
        let key = if name.is_empty() {
            "index.html"
        } else {
            name.as_ref()
        };
        if let Some(data) = files.get(key) {
            let mime = mime_guess::from_path(key).first_or_octet_stream();
            let mut response = Response::from_data(data.clone());
            for (name, value) in [
                ("Content-Type", mime.as_ref()),
                ("Content-Security-Policy", CSP),
                ("X-Content-Type-Options", "nosniff"),
                ("Cache-Control", "no-store"),
            ] {
                response.add_header(Header::from_bytes(name, value).map_err(|_| FAILED)?);
            }
            let served = key.to_owned();
            req.respond(response).map_err(|_| FAILED)?;
            counts.lock().map_err(|_| FAILED)?.served.insert(served);
            return Ok(());
        }
        let mut counts = counts.lock().map_err(|_| FAILED)?;
        if key != "favicon.ico" && counts.missing.len() < 1024 {
            counts.missing.insert(files::digest(key.as_bytes()));
        }
    }
    req.respond(Response::empty(404)).map_err(|_| FAILED)
}

fn browser(proxy: &str) -> Command {
    let mut cmd = Command::new("/agent-browser");
    cmd.env("AGENT_BROWSER_PROXY", proxy).args([
        "--session",
        "preview",
        "--json",
        "--headed",
        "false",
        "--executable-path",
        CHROMIUM,
        "--no-webmcp",
        "--engine",
        "chrome",
        "--proxy-bypass",
        "<-loopback>",
        "--args",
        FLAGS,
        "batch",
        "--bail",
    ]);
    cmd
}

fn batch(cmd: &mut Command, commands: Vec<Value>) -> Result<Vec<Value>> {
    let mut source = tempfile::tempfile().map_err(|_| FAILED)?;
    serde_json::to_writer(&mut source, &commands).map_err(|_| FAILED)?;
    let raw = process::output(cmd, &mut source, Duration::from_secs(16), 2_000_000)
        .map_err(|_| FAILED)?;
    let rows: Vec<Value> = serde_json::from_slice(&raw).map_err(|_| FAILED)?;
    if rows.len() != commands.len()
        || rows
            .iter()
            .any(|r| r["success"] != true || r.get("result").is_none())
    {
        return Err(FAILED);
    }
    Ok(rows
        .into_iter()
        .map(|mut row| row["result"].take())
        .collect())
}

fn same_origin(row: &Value, origin: &str) -> bool {
    row["url"]
        .as_str()
        .is_some_and(|url| url.starts_with(&format!("{origin}/")))
}

fn observe(
    action: &[String],
    origin: &str,
    counts: &Mutex<Counts>,
    mut run: impl FnMut(Vec<Value>) -> Result<Vec<Value>>,
) -> Result<Value> {
    let mut commands = vec![];
    if action == ["open"] {
        commands.push(json!(["open", format!("{origin}/")]));
    } else if !action.is_empty() {
        commands.push(json!(action));
    }
    commands.extend([
        json!(["get", "url"]),
        json!(["eval", include_str!("measure.js")]),
        json!(["snapshot", "-i"]),
        json!(["errors"]),
        json!(["console"]),
    ]);
    let mut rows = run(commands)?;
    let [.., url, values, controls, errors, console] = rows.as_mut_slice() else {
        return Err(FAILED);
    };
    let counts = counts.lock().map_err(|_| FAILED)?;
    if !same_origin(url, origin) || !counts.served.contains("index.html") {
        return Err(FAILED);
    }
    let mut measured = values.get_mut("result").ok_or(FAILED)?.take();
    let clipped = measured["clipped"].as_array().ok_or(FAILED)?.len();
    measured["clippedCount"] = json!(clipped);
    measured["networkErrors"] = json!(counts.missing.len() + counts.blocked);
    let controls = compact(controls["snapshot"].as_str().ok_or(FAILED)?);
    let summarize = |v: &Value| v.to_string().chars().take(1024).collect::<String>();
    Ok(
        json!({"origin":origin,"assets":counts.served.len(),"measurements":measured,
        "controls":controls,"errors":summarize(&errors["errors"]),"console":summarize(&console["messages"])}),
    )
}

/// Rows of one kind kept from a long run. A game board names each of its cells.
const RUN: usize = 12;

/// The controls of a page, with long runs of one kind cut short.
fn compact(snapshot: &str) -> String {
    let kind = |line: &str| {
        let item = line.trim_start().trim_start_matches("- ");
        item.split([' ', ':']).next().unwrap_or_default().to_owned()
    };
    let lines: Vec<_> = snapshot.lines().collect();
    let mut kept = Vec::new();
    for run in lines.chunk_by(|a, b| kind(a) == kind(b)) {
        let shown = if run.len() > RUN + 1 { RUN } else { run.len() };
        kept.extend(run[..shown].iter().map(|s| (*s).to_owned()));
        if shown < run.len() {
            kept.push(format!("… {} more {}", run.len() - shown, kind(run[0])));
        }
    }
    kept.join("\n").chars().take(12000).collect()
}

fn capture(
    path: &Path,
    origin: &str,
    run: impl FnOnce(Vec<Value>) -> Result<Vec<Value>>,
) -> String {
    let _ = std::fs::remove_file(path);
    let image = run(vec![json!(["screenshot", path]), json!(["get", "url"])])
        .ok()
        .filter(|rows| rows.last().is_some_and(|v| same_origin(v, origin)))
        .and_then(|_| files::read(path, 3 * MIB).ok())
        .map(|data| STANDARD.encode(data))
        .unwrap_or_default();
    let _ = std::fs::remove_file(path);
    image
}

fn verified(root: &Path, digest: &str) -> Result<Assets> {
    let files = files::assets(root, false, &AtomicBool::new(false))?;
    if files::manifest(&files) != digest {
        return Err(FAILED);
    }
    Ok(files)
}

pub fn run() -> Result<()> {
    if std::env::current_exe().map_err(|_| FAILED)? != Path::new("/worker")
        || std::env::current_dir().map_err(|_| FAILED)? != Path::new("/profile")
    {
        return Err(FAILED);
    }
    setrlimit(
        Resource::Fsize,
        Rlimit {
            current: Some(64_000_000),
            maximum: Some(64_000_000),
        },
    )
    .map_err(|_| FAILED)?;
    let files = verified(Path::new("/build"), &std::env::args().nth(1).ok_or(FAILED)?)?;
    let server = Server::http(("127.0.0.1", 0)).map_err(|_| FAILED)?;
    let address = server.server_addr().to_string();
    let origin = format!("http://{address}");
    let counts = Arc::new(Mutex::new(Counts::default()));
    let shared = counts.clone();
    std::thread::Builder::new()
        .name("jarvis-preview-http".into())
        .spawn(move || {
            for request in server.incoming_requests() {
                let _ = respond(request, &address, &files, &shared);
            }
        })
        .map_err(|_| FAILED)?;
    let mut input = io::stdin().lock();
    let mut output = io::stdout().lock();
    loop {
        let mut line = Vec::new();
        if input
            .by_ref()
            .take(8192)
            .read_until(b'\n', &mut line)
            .map_err(|_| FAILED)?
            == 0
        {
            return Ok(());
        }
        if !line.ends_with(b"\n") {
            return Err(FAILED);
        }
        let command: Vec<String> = serde_json::from_slice(&line).map_err(|_| FAILED)?;
        let capture_page = command.first().is_some_and(|s| s == "capture");
        let action = &command[usize::from(capture_page)..];
        let run = |commands| batch(&mut browser(&origin), commands);
        let observation = observe(action, &origin, &counts, run)?;
        if capture_page {
            let frame = capture(Path::new("/profile/viewport.png"), &origin, run);
            write!(output, "{frame}\t").map_err(|_| FAILED)?;
        }
        writeln!(output, "{observation}")
            .and_then(|_| output.flush())
            .map_err(|_| FAILED)?;
    }
}

#[cfg(test)]
mod tests;
