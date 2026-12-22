//! User-facing commands over the device-authenticated gateway.
use super::{Profile, Reply, storage};
use anyhow::{Context, Result, ensure};
use jarvis_gateway::Gateway;
use serde_json::{Value, json};
use std::{
    io::{self, IsTerminal, Write},
    sync::atomic::{AtomicBool, Ordering},
};
const SIGN_IN: &str = "FAIL not signed in  -> run `jarvis login`";

pub fn login(
    p: &Profile,
    explicit: Option<&str>,
    needed: bool,
    cancel: &AtomicBool,
) -> Result<Reply> {
    let mut line = String::new();
    let raw = if let Some(s) = explicit.or(p.server().0) {
        s
    } else if io::stdin().is_terminal() {
        eprint!("Jarvis server HTTPS URL: ");
        io::stderr().flush()?;
        io::stdin().read_line(&mut line)?;
        line.trim()
    } else {
        return Ok(Reply::error(
            2,
            "jarvis: pass --server <HTTPS URL> or run `jarvis server <HTTPS URL>`.",
        ));
    };
    let server = super::profile::normalize(raw).map_err(anyhow::Error::msg)?;
    if let Err(error) = jarvis_gateway::login(
        &p.state,
        &server,
        needed,
        &mut |s| {
            println!("{s}");
            let _ = io::stdout().flush();
        },
        cancel,
    ) {
        return Ok(Reply::error(
            if cancel.load(Ordering::Acquire) {
                130
            } else {
                1
            },
            error,
        ));
    }
    Ok(Reply::fields(
        0,
        format!("Signed in to {server}."),
        json!({}),
    ))
}
pub fn logout(p: &Profile) -> Result<Reply> {
    let data = jarvis_gateway::logout(&p.state).map_err(anyhow::Error::msg)?;
    let msg = if data["signed_out"] != true {
        "note Not signed in.".into()
    } else if data["revoked"] == true {
        format!("ok   signed out of {}", text(&data["server"]))
    } else {
        "note Cleared local sign-in. Could not revoke the device on the server.".into()
    };
    Ok(Reply::fields(0, msg, data))
}
fn text(v: &Value) -> &str {
    v.as_str().unwrap_or("")
}
pub fn models(g: &Gateway, cancel: &AtomicBool) -> Result<Vec<Value>> {
    g.models(cancel).map_err(anyhow::Error::msg)
}
pub fn status(p: &Profile, as_json: bool, doctor: bool, cancel: &AtomicBool) -> Result<Reply> {
    let signed = Gateway::new(p.state.clone()).ok();
    let (server, source) = p.server();
    let active = signed.as_ref().map(Gateway::server).or(server);
    let mut model = None;
    let mut issue = String::new();
    let mut linked = Value::Null;
    if let Some(ref g) = signed {
        std::thread::scope(|scope| {
            let spotify = (!doctor).then(|| {
                scope.spawn(|| g.request("GET", "/gateway/v1/spotify/status", &Value::Null, cancel))
            });
            match g.probe(None, cancel) {
                Ok(report) => model = Some(report),
                Err(error) => issue = storage::redacted(&error),
            }
            if let Some(Ok(Ok(value))) = spotify.map(|h| h.join()) {
                linked = value["linked"].clone();
            }
        });
    }
    let cached = p.cache.join("vad").join("silero_vad.onnx");
    if doctor {
        let check = |what: String, pass: bool, fix: &str| json!({"what":what,"status":if pass{"ok"}else{"fail"},"fix":fix});
        let mut checks = vec![
            check(
                format!("backend server ({})", server.unwrap_or("unset")),
                server.is_some(),
                "run `jarvis server <HTTPS URL>`",
            ),
            check("signed in".into(), signed.is_some(), "run `jarvis login`"),
        ];
        if let Some(g) = signed {
            checks.push(check(
                format!("gateway reachable ({})", g.server()),
                model.is_some(),
                if issue.is_empty() {
                    "check server"
                } else {
                    &issue
                },
            ));
        }
        checks.push(check(
            format!("Silero VAD cache ({})", cached.display()),
            cached.is_file(),
            "run `jarvis wake test` to download public Silero VAD",
        ));
        let failed = checks.iter().any(|c| c["status"] != "ok");
        let lines = checks
            .iter()
            .map(|c| {
                if c["status"] == "ok" {
                    format!("ok   {}", text(&c["what"]))
                } else {
                    format!("FAIL {}  -> {}", text(&c["what"]), text(&c["fix"]))
                }
            })
            .collect::<Vec<_>>();
        return Ok(Reply::fields(
            u8::from(failed),
            lines.join("\n"),
            json!({"checks":checks}),
        ));
    }
    let name = model.as_ref().and_then(|v| v["name"].as_str());
    let payload = json!({"version":super::display_version(),"signed_in":signed.is_some(),"server":active,"server_source":source,"model":name,"model_reachable":model.is_some(),"spotify_linked":linked,"vad_cached":cached.is_file()});
    let mut result = format!(
        "Jarvis {}\nServer:  {} ({source})\nAccount: {}",
        super::display_version(),
        active.unwrap_or("not configured"),
        if signed.is_some() {
            "signed in"
        } else {
            "not signed in (run `jarvis login`)"
        }
    );
    if signed.is_some() {
        result.push_str(&format!(
            "\nModel:   {}",
            name.unwrap_or(if model.is_some() {
                "reachable"
            } else {
                "unreachable"
            })
        ));
    }
    if let Some(on) = linked.as_bool() {
        result.push_str(if on {
            "\nSpotify: connected"
        } else {
            "\nSpotify: not connected"
        });
    }
    result.push_str(if cached.is_file() {
        "\nVAD:     cached"
    } else {
        "\nVAD:     not downloaded yet"
    });
    if as_json {
        result = serde_json::to_string_pretty(&payload)?;
    }
    Ok(Reply::fields(0, result, payload))
}
pub fn query(p: &Profile, which: &str, action: &str, cancel: &AtomicBool) -> Result<Reply> {
    let Ok(g) = Gateway::new(p.state.clone()) else {
        let value = match which {
            "model" => json!({"signed_in":false}),
            "spotify" => json!({"configured":false,"linked":false}),
            "wake" => json!({"available":false}),
            _ => json!({"output":SIGN_IN}),
        };
        return Ok(Reply::fields(1, SIGN_IN, value));
    };
    let get = |route| {
        g.request("GET", route, &Value::Null, cancel)
            .map_err(anyhow::Error::msg)
    };
    let (value, line) = match (which, action) {
        ("model", _) => return Ok(model_report(&g, cancel)),
        ("spotify", _) => return spotify(&g, action, cancel),
        ("usage", _) => {
            let mut d = get("/gateway/v1/usage")?;
            ensure!(d.is_object(), "Invalid usage report");
            d["server"] = json!(g.server());
            let lines = jarvis_gateway::format_usage_lines(
                &d,
                p.text("chat", "time_format", "12h") == "24h",
            );
            (d, lines.join("\n"))
        }
        ("wake", _) => {
            let mut info = match get("/gateway/v1/wake") {
                Ok(info) if info.is_object() => info,
                Ok(_) => return Ok(wake_error("Invalid wake metadata.")),
                Err(error) => return Ok(wake_error(&error.to_string())),
            };
            if action == "test" {
                if let Err(error) = verify_vad(p, &g, cancel) {
                    return Ok(wake_error(&error.to_string()));
                }
                let path = p.vad_path();
                info["vad_path"] = json!(path);
                info["vad_verified"] = json!(true);
                return Ok(Reply::fields(
                    0,
                    format!("ok   Silero VAD verified at {}", path.display()),
                    info,
                ));
            }
            let available = info["available"] == true;
            let phrases = info["phrases"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .collect::<Vec<_>>()
                .join(", ");
            (
                info,
                if available {
                    let phrases = if phrases.is_empty() {
                        "hey jarvis"
                    } else {
                        &phrases
                    };
                    format!("ok   server-side wake available ({phrases})")
                } else {
                    "note Server-side wake-word listening is not enabled on this server.".into()
                },
            )
        }
        _ => anyhow::bail!("Unknown command"),
    };
    Ok(Reply::fields(0, storage::redacted(&line), value))
}

fn model_report(g: &Gateway, cancel: &AtomicBool) -> Reply {
    let start = std::time::Instant::now();
    let (model, summary) = match g.probe(None, cancel) {
        Ok(model) => {
            let name = model["name"].as_str().unwrap_or("remote model");
            let state = model["state"]
                .as_str()
                .filter(|s| !s.is_empty())
                .unwrap_or("state unknown");
            let latency = &model["latency_ms"];
            let summary = format!("reachable, {name} ({state}, {latency} ms)");
            (model, summary)
        }
        Err(issue) => (
            Value::Null,
            format!("{issue} ({} ms)", start.elapsed().as_millis()),
        ),
    };
    let reachable = model["reachable"] == true;
    Reply::fields(
        u8::from(!reachable),
        format!(
            "gateway {}\nnote Model switching runs on the host machine (`jarvisctl model`).",
            storage::redacted(&summary)
        ),
        json!({"server":g.server(),"reachable":reachable,"name":model["name"],"state":model["state"],
            "context":model["context"],"pictures":model["pictures"],"read_only":true}),
    )
}

fn wake_error(message: &str) -> Reply {
    let error = storage::redacted(message);
    Reply::fields(
        1,
        format!("FAIL {error}"),
        json!({"available":false,"error":error}),
    )
}

fn verify_vad(p: &Profile, g: &Gateway, cancel: &AtomicBool) -> Result<()> {
    use jarvis_contracts::LIMITS;
    use sha2::{Digest, Sha256};
    const HASH: &str = LIMITS.at("speech_detector").at("sha256").words();
    let verified = |bytes: &[u8]| jarvis_contracts::words::hex(&Sha256::digest(bytes)) == HASH;
    let path = p.vad_path();
    if path
        .symlink_metadata()
        .is_ok_and(|m| m.is_file() && m.len() <= 16 * 1024 * 1024)
        && std::fs::read(&path).is_ok_and(|bytes| verified(&bytes))
    {
        return Ok(());
    }
    let bytes = g
        .request_bytes("GET", "/gateway/v1/vad/model", &Value::Null, cancel)
        .map_err(|error| anyhow::anyhow!("Could not download Silero VAD model: {error}"))?;
    ensure!(
        verified(&bytes),
        "Silero VAD model failed SHA-256 verification."
    );
    ensure!(!cancel.load(Ordering::Acquire), "Request cancelled.");
    super::profile::atomic(&path, &bytes)?;
    Ok(())
}

fn spotify(g: &Gateway, action: &str, cancel: &AtomicBool) -> Result<Reply> {
    let (method, route, body) = match action {
        "login" => ("POST", "/gateway/v1/spotify/connect", json!({})),
        "logout" => ("POST", "/gateway/v1/spotify/disconnect", json!({})),
        _ => ("GET", "/gateway/v1/spotify/status", Value::Null),
    };
    let data = match g.request(method, route, &body, cancel) {
        Ok(data) => data,
        Err(message) => {
            // A gateway error can echo a one-time browser ticket. Only display it on login success.
            let message = if message.to_ascii_lowercase().contains("ticket=") {
                "Spotify request failed.".into()
            } else {
                storage::redacted(&message)
            };
            return Ok(Reply::fields(
                1,
                format!("FAIL {message}"),
                json!({"error":message}),
            ));
        }
    };
    let (value, line) = match action {
        "login" => {
            let url = data["url"]
                .as_str()
                .context("Missing Spotify connection URL")?;
            ensure!(
                url.starts_with("https://") && !url.chars().any(char::is_control),
                "Invalid connection URL"
            );
            let expires = data["expires_in"].as_u64().unwrap_or(600);
            (
                json!({"url":url,"expires_in":expires}),
                format!(
                    "Open this link to connect Spotify (valid for {} min):\n  {url}",
                    expires / 60
                ),
            )
        }
        "logout" => (
            json!({"disconnected":true,"linked":false}),
            "ok   Spotify disconnected".into(),
        ),
        _ => {
            let configured = data["configured"] == true;
            let linked = data["linked"] == true;
            (
                json!({"configured":configured,"linked":linked}),
                if !configured {
                    "note Spotify is not configured on this server."
                } else if linked {
                    "ok   Spotify connected (shared with Jarvis Web)"
                } else {
                    "FAIL Spotify not connected  -> run `jarvis spotify login`"
                }
                .into(),
            )
        }
    };
    Ok(Reply::fields(0, line, value))
}

#[cfg(test)]
mod parity_tests;
