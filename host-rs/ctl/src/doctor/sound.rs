//! What Jarvis hears and speaks with: the voice's files, the speech model, the programs it runs, the
//! microphone, the lock screen, and the two speech servers.

use std::{
    fs,
    io::{self, Read as _, Write as _},
    net::{SocketAddr, TcpStream, ToSocketAddrs as _},
    os::unix::net::UnixStream,
    path::{Path, PathBuf},
    thread,
    time::{Duration, Instant},
};

use jarvis_services::builds;
use jarvis_settings::{
    folders::{expanded, pure},
    is_this_computer,
};
use jarvis_system::{ran::Ran, service};
use rustix::net::sockopt::socket_peercred;
use serde_json::{Value, json};

use crate::{
    doctor::{
        Known,
        models::{self, KOKORO, voice_files},
        words::{Check, KNOWS, Part, say},
    },
    line::LINE,
    status::first_line,
};

const VOXTYPE: Duration = Duration::from_secs(10);
const GRAPH: Duration = Duration::from_secs(5);
const LOCK: Duration = Duration::from_secs(2);
const AZURE: Duration = Duration::from_secs(30);
/// For the speech server to take a connection, and to answer.
const CONNECT: Duration = Duration::from_millis(500);
const HEALTH: Duration = Duration::from_secs(1);
/// For the speech process to say hello: it says nothing while it loads what it was set to.
const HELLO: Duration = Duration::from_secs(20);
const WHISPER: &str = "whisper";
const AZURE_HELPER: &str = "packages/jarvis-host/src/jarvis_host/azure_wake_helper.py";
/// So much is shown of what the helper said.
const REASON: usize = 160;

/// The files of the voice that speaks, and of the user's own voice on top of it.
pub fn voices(known: &Known) -> Part {
    let audio = &known.values["audio"];
    let mut part = Part::default();
    let detector = known.data(models::DETECTOR);
    let fix = say("fetch_models", &[]);
    for file in [detector].into_iter().chain(voice_files(known, None)) {
        let what = say("file", &[("path", &file)]);
        let there = Path::new(&file).is_file();
        part.check(Check::new(there, what, fix.clone()));
    }
    if let Some(name) = text(&audio["voice"]).strip_prefix("rvc:") {
        converted(
            known,
            &audio["rvc"],
            &audio["rvc"]["voices"][name],
            &mut part,
        );
    }
    part
}

/// The runtime and the files of a voice that converts another one's speech.
fn converted(known: &Known, settings: &Value, voice: &Value, part: &mut Part) {
    let folder = text(&settings["directory"]);
    let set = |path: &str| !matches!(path, "" | ".");
    let python = match text(&settings["python"]) {
        own if set(own) => own.to_owned(),
        _ => pure(&format!("{folder}/.venv/bin/python")),
    };
    let weights = pure(&format!("{folder}/assets/hubert_base"));
    let mut files = vec![
        pure(&format!("{folder}/infer/cli.py")),
        format!("{weights}/config.json"),
        format!("{weights}/preprocessor_config.json"),
        text(&voice["model"]).to_owned(),
    ];
    if settings["f0_method"] == "rmvpe" {
        files.push(pure(&format!("{folder}/assets/rmvpe/rmvpe.pt")));
    }
    let index = text(&voice["index"]);
    if set(index) && voice["index_rate"].as_f64().is_some_and(|rate| rate > 0.0) {
        files.push(index.to_owned());
    }
    let mut check = |ok, what: &str, about: &[(&str, &str)]| {
        part.check(Check::of(ok, what, "rvc_fix", about));
    };
    check(
        builds::runs(Path::new(&python)),
        "rvc_python",
        &[("path", &python)],
    );
    check(known.finds("ffmpeg"), "rvc_ffmpeg", &[]);
    for file in &files {
        check(Path::new(file).is_file(), "rvc_file", &[("path", file)]);
    }
    let is_there = |name| Path::new(&weights).join(name).is_file();
    let there = ["model.safetensors", "pytorch_model.bin"]
        .into_iter()
        .any(is_there);
    check(there, "rvc_weights", &[("folder", &weights)]);
}

/// The model that turns speech into text. None with a speech server. Of an engine that keeps its
/// models in a form of its own, Voxtype itself tells.
pub fn speech_model(known: &Known) -> Part {
    let audio = &known.values["audio"];
    let (engine, name) = (
        text(&audio["transcribe_engine"]),
        text(&audio["transcribe_model"]),
    );
    if !text(&audio["speech_server"]).is_empty() {
        return Part::default();
    }
    let is_there = |file: &str, fix| {
        let there = Path::new(file).is_file();
        Check::of(there, "speech_model", fix, &[("name", file)]).into()
    };
    if KNOWS.file_engines.iter().any(|one| one == engine) && name.starts_with('/') {
        return is_there(name, "speech_model_fix");
    }
    if !matches!(engine, "" | WHISPER) || name.is_empty() {
        return Part::default();
    }
    if name.starts_with('/') {
        return is_there(&pure(name), "speech_model_voxtype");
    }
    if let Some(installed) = installed(known) {
        let found = installed.iter().any(|one| one == name);
        let what = match found {
            true => "speech_model_installed",
            false => "speech_model_missing",
        };
        return Check::of(found, what, "speech_model_voxtype", &[("name", name)]).into();
    }
    let folder = &known.place.data_home;
    let file = pure(&format!("{folder}/voxtype/models/ggml-{name}.bin"));
    is_there(&file, "speech_model_voxtype")
}

/// The Whisper models that Voxtype has. `None` when it does not say.
fn installed(known: &Known) -> Option<Vec<String>> {
    let mut command = known.program("voxtype");
    command.args(["info", "models", "--json", "--engine", WHISPER]);
    let ran = Ran::of(&mut command, VOXTYPE).ok().filter(Ran::succeeded)?;
    let said: Value = serde_json::from_slice(&ran.out).ok()?;
    let listed = said["engines"][WHISPER]["models"].as_array()?;
    let installed = listed.iter().filter(|model| model["installed"] == true);
    let names = installed.filter_map(|model| model["name"].as_str());
    Some(names.map(str::to_owned).collect())
}

/// The programs Jarvis runs.
pub fn tools(known: &Known) -> Part {
    let values = &known.values;
    let audio = &values["audio"];
    let mut part = Part::default();
    // Who is playing: the source of the PC's audio, and follow-ups that are shut over it.
    let graph = audio["listen_to_pc"] == true || audio["follow_up_over_audio"] != true;
    let graph = graph.then_some(&KNOWS.graph_tool);
    for tool in KNOWS.tools.iter().chain(graph) {
        let about = [("tool", &**tool)];
        part.check(Check::of(known.finds(tool), "tool", "tool_fix", &about));
    }
    for optional in &KNOWS.optional_tools {
        if !known.finds(&optional.tool) {
            let about = [
                ("tool", &*optional.tool),
                ("package", &optional.package),
                ("without", &optional.without),
            ];
            part.note("tool_missing", &about);
        }
    }
    if values["chat"]["browser"] == true || values["agent"]["browser"] == true {
        let browser = &KNOWS.browser;
        let there = known.finds(&browser.program);
        let about = [("tool", &*browser.program), ("program", &browser.program)];
        part.check(Check::of(there, "tool", "browser_fix", &about));
        if there {
            let chrome = browser.on_path.iter().any(|name| known.finds(name))
                || browser.in_home.iter().any(|way| lies(&known.home, way));
            part.check(Check::of(chrome, "chrome", "chrome_fix", &about));
        }
    }
    part
}

/// Whether there is a file at `way` below `folder`, where `*` is any part of a name.
fn lies(folder: &Path, way: &str) -> bool {
    let Some((name, rest)) = way.split_once('/') else {
        return named(folder, way).iter().any(|path| path.is_file());
    };
    named(folder, name).iter().any(|path| lies(path, rest))
}

fn named(folder: &Path, name: &str) -> Vec<PathBuf> {
    let Some((begin, end)) = name.split_once('*') else {
        return vec![folder.join(name)];
    };
    let entries = fs::read_dir(folder).into_iter().flatten().flatten();
    let fits = entries.filter(|entry| {
        let name = entry.file_name();
        let name = name.to_string_lossy();
        name.strip_prefix(begin)
            .is_some_and(|rest| rest.ends_with(end))
    });
    fits.map(|entry| entry.path()).collect()
}

/// A microphone that is named in the settings. `PipeWire` may take another one in its place, so
/// this tells a mistyped name from one that works.
pub fn source(known: &Known) -> Part {
    let source = text(&known.values["audio"]["source"]);
    if source.is_empty() {
        return Part::default();
    }
    let about = [("source", source)];
    let graph = Ran::of(&mut known.program(&KNOWS.graph_tool), GRAPH);
    let graph: Option<Value> = graph
        .ok()
        .and_then(|ran| serde_json::from_slice(&ran.out).ok());
    let Some(graph) = graph.filter(jarvis_services::holds) else {
        return Check::of(false, "source_unknown", "source_unknown_fix", &about).into();
    };
    let is_it = |item: &Value| {
        let props = &item["info"]["props"];
        let kind = props["media.class"].as_str().unwrap_or_default();
        let is = |name| jarvis_services::text_of(&props[name]) == source;
        kind.starts_with("Audio/Source") && (is("node.name") || is("object.serial"))
    };
    let found = graph.as_array().is_some_and(|all| all.iter().any(is_it));
    let what = if found { "source" } else { "source_missing" };
    Check::of(found, what, "source_fix", &about).into()
}

/// Whether the shell says if the screen is locked, when Jarvis must not listen there.
pub fn lock(known: &Known) -> Part {
    if known.values["audio"]["listen_when_locked"] == true {
        return Part::default();
    }
    let [program, words @ ..] = &KNOWS.lock_query[..] else {
        return Part::default();
    };
    let ran = Ran::of(known.program(program).args(words), LOCK);
    let said = ran.ok().filter(Ran::succeeded).map(|ran| ran.text());
    let state = match said.as_deref() {
        Some("true") => "locked",
        Some("false") => "unlocked",
        _ => "unknown",
    };
    let about = [("state", state)];
    Check::of(state != "unknown", "lock", "lock_fix", &about).into()
}

/// The Azure wake word, whose helper tries the model without a network.
pub fn azure(known: &Known) -> Part {
    let audio = &known.values["audio"];
    if audio["wake_engine"] != "azure" {
        return Part::default();
    }
    let set = text(&audio["azure_keyword_model"]);
    let own = text(&audio["azure_python"]);
    let whole = |path: &str| expanded(path, &known.home).unwrap_or_else(|| path.into());
    let model = whole(set);
    let python = match own {
        "" => PathBuf::from(known.data(&KNOWS.azure_python)),
        own => whole(own),
    };
    let there = !set.is_empty() && model.is_file();
    let unset = say("azure_unset", &[]);
    let shown = if set.is_empty() { &*unset } else { set };
    let mut part = Part::default();
    let about = [("model", shown)];
    part.check(Check::of(there, "azure_model", "azure_model_fix", &about));
    let shown = python.display().to_string();
    let about = [("path", &*shown)];
    let runs = python.is_file();
    part.check(Check::of(runs, "azure_python", "azure_python_fix", &about));
    if there && runs {
        let why = tried(known, &python, &model);
        let why = why.map(|why| format!(" ({})", why.chars().take(REASON).collect::<String>()));
        let about = [("why", why.as_deref().unwrap_or_default())];
        let check = Check::of(why.is_none(), "azure_loads", "azure_loads_fix", &about);
        part.check(check);
    }
    part
}

/// Why the helper cannot use the model. It gets a network of its own without a way out, and nothing
/// of this process's environment.
fn tried(known: &Known, python: &Path, model: &Path) -> Option<String> {
    let mut command = known.program("unshare");
    command
        .args(["--map-current-user", "--net", "--"])
        .arg(python);
    command.arg("-I").arg(known.checkout.join(AZURE_HELPER));
    command.arg(model).arg("--check").env_clear();
    command.envs([("PATH", "/usr/bin:/bin"), ("LANG", "C.UTF-8")]);
    match Ran::of(&mut command, AZURE) {
        Err(why) if why.kind() == io::ErrorKind::TimedOut => Some(say(
            "python_slow",
            &[("seconds", &AZURE.as_secs().to_string())],
        )),
        Err(why) => Some(jarvis_services::trouble(&why, "unshare")),
        Ok(ran) if ran.succeeded() => None,
        Ok(ran) => {
            let said = String::from_utf8_lossy(&ran.err);
            Some(said.trim().lines().next().unwrap_or("?").to_owned())
        }
    }
}

/// Whether the user's speech server answers. It transcribes nothing.
pub fn speech_server(known: &Known, essential: bool) -> Part {
    let set = text(&known.values["audio"]["speech_server"]);
    if set.is_empty() {
        return Part::default();
    }
    let address = set.strip_prefix("http://").unwrap_or_default();
    let address = address.trim_end_matches('/');
    let is_well = healthy(address).unwrap_or(false);
    told_of_server(set, address, is_well, essential)
}

/// With `essential`, a server on another computer that is off is a note: nothing here mends it, and
/// `install.sh` need not end there.
fn told_of_server(set: &str, address: &str, is_well: bool, essential: bool) -> Part {
    let about = [("address", set)];
    let host = address.rsplit_once(':').map_or(address, |(host, _)| host);
    let host = host.trim_start_matches('[').trim_end_matches(']');
    if essential && !is_well && !is_this_computer(host) {
        let mut part = Part::default();
        part.note("speech_server_off", &about);
        return part;
    }
    Check::of(is_well, "speech_server", "speech_server_fix", &about).into()
}

fn healthy(host: &str) -> io::Result<bool> {
    let all: Vec<SocketAddr> = host.to_socket_addrs()?.collect();
    let address = all.first().ok_or(io::ErrorKind::NotFound)?;
    let mut server = TcpStream::connect_timeout(address, CONNECT)?;
    server.set_write_timeout(Some(HEALTH))?;
    let asks = format!("GET /health HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n");
    server.write_all(asks.as_bytes())?;
    // The whole wait is one: a server that sends a byte now and then has no more.
    let until = Instant::now() + HEALTH;
    let mut said = Vec::new();
    let mut piece = [0; 256];
    while !said.contains(&b'\n') && said.len() < 4096 {
        let left = until.saturating_duration_since(Instant::now());
        server.set_read_timeout(Some(left.max(Duration::from_millis(1))))?;
        match server.read(&mut piece)? {
            0 => break,
            read => said.extend_from_slice(&piece[..read]),
        }
        if left.is_zero() {
            return Err(io::ErrorKind::TimedOut.into());
        }
    }
    let first = String::from_utf8_lossy(&said);
    let mut words = first.split_whitespace();
    let is_http = words.next().is_some_and(|word| word.starts_with("HTTP/1."));
    Ok(is_http && words.next() == Some("200"))
}

/// The speech process, which runs while the voice service or the web chat does. It is spoken to only
/// beside one of them.
pub fn speech_process(known: &Known, no_service: bool) -> Part {
    if known.values["strata"]["mode"] == "backend" {
        return Part::default();
    }
    let unit = jarvis_services::units::SPEECH;
    let file = format!("{}/{unit}", known.place.unit_folder());
    let there = Path::new(&file).is_file();
    let mut part = Part::from(Check::of(there, "speech_unit", "setup", &[("path", &file)]));
    let is_used = || {
        let users = [
            jarvis_services::units::JARVIS,
            jarvis_services::units::WEBCHAT,
        ];
        // Both at once: a systemd that hangs costs its limit once.
        thread::scope(|all| {
            let asked = users.map(|user| all.spawn(move || known.unit(user) == "active"));
            asked.into_iter().any(|asked| asked.join().unwrap_or(false))
        })
    };
    if !no_service && is_used() {
        let answers = says_hello(known).unwrap_or(false);
        let about = [("unit", unit)];
        let check = Check::of(answers, "speech_process", "speech_process_fix", &about);
        part.check(check);
    }
    part
}

/// Whether the process says hello in the words of this version. That loads no voice and no model.
fn says_hello(known: &Known) -> Option<bool> {
    let mut process: UnixStream = service::connect(&service::socket("speech.sock")).ok()?;
    let peer = socket_peercred(&process).ok()?;
    if peer.uid != rustix::process::getuid() {
        return Some(false);
    }
    let hello = json!({
        "hello": KNOWS.speech.name,
        "version": KNOWS.speech.version,
        "as": "tool",
        "data_dir": known.values["data_dir"],
        "audio": known.values["audio"],
    });
    process.set_write_timeout(Some(HELLO)).ok()?;
    process.write_all(format!("{hello}\n").as_bytes()).ok()?;
    let line = first_line(&mut process, Instant::now() + HELLO).ok()?;
    let said: Value = serde_json::from_slice(&line).ok()?;
    let is_it = said["hello"] == *KNOWS.speech.name && said["version"] == KNOWS.speech.version;
    Some(is_it)
}

/// The files of the wake words that are on, and which of them are there.
pub fn wake(known: &Known) -> (Part, Vec<String>) {
    let audio = &known.values["audio"];
    let folder = known.data(&LINE.shown.wake_folder);
    let named = |names: &Value| -> Vec<String> {
        let names = names.as_array().into_iter().flatten();
        names.map(|name| text(name).to_owned()).collect()
    };
    let words = named(&audio["wake_words"]);
    let file = |name: &String| format!("{folder}/{name}{}", LINE.shown.wake_suffix);
    let (there, gone): (Vec<_>, Vec<_>) = words
        .iter()
        .partition(|name| Path::new(&file(name)).is_file());
    let fix = say("fetch_models", &[]);
    let names: Vec<_> = there.iter().map(|name| name.as_str()).collect();
    let what = match there.is_empty() {
        true => say("wake_none", &[("folder", &folder)]),
        false => say("wake", &[("names", &names.join(", "))]),
    };
    let mut part = Part::from(Check::new(!there.is_empty(), what, fix));
    for name in gone {
        let about = [("name", &**name), ("path", &*file(name))];
        part.note("wake_untrained", &about);
    }
    for name in audio["wake_thresholds"].as_object().into_iter().flatten() {
        if !words.contains(name.0) {
            part.note("wake_threshold", &[("name", name.0)]);
        }
    }
    (part, there.into_iter().map(file).collect())
}

/// The check of a singer, except for the files of its runner, which `models` compares.
pub fn singing_voice(known: &Known) -> Check {
    let voice = models::singing_voice(known);
    let files = voice_files(known, Some(&format!("{KOKORO}:{voice}")));
    let there = files.iter().all(|file| Path::new(file).is_file());
    Check::of(there, "sing_voice", "sing_fix", &[("voice", &voice)])
}

/// A text of the settings, empty for one that is not set.
pub fn text(value: &Value) -> &str {
    value.as_str().unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_speech_server_of_another_computer_that_is_off_is_a_note_where_only_the_essential_counts() {
        let told = |host: &str, is_well, essential| {
            let address = format!("{host}:8178");
            let part = told_of_server(&format!("http://{address}"), &address, is_well, essential);
            (part.checks.first().map(|check| check.ok), part.notes.len())
        };
        for far in ["100.64.0.1", "[fd7a:115c:a1e0::1]"] {
            assert_eq!(told(far, false, true), (None, 1), "{far}");
            assert_eq!(told(far, false, false), (Some(false), 0), "{far}");
            assert_eq!(told(far, true, true), (Some(true), 0), "{far}");
        }
        for here in ["127.0.0.1", "[::1]", "localhost"] {
            assert_eq!(told(here, false, true), (Some(false), 0), "{here}");
        }
    }
}
