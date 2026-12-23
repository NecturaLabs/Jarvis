//! What the server knows before its first request: `Hello` in `jarvis-web`, as JSON.
//!
//! Python tells the same when it starts the program (`front.py`), and `tests/test_webchat_serve.py`
//! compares the two.

use std::{
    collections::BTreeSet,
    env, fs,
    path::{Path, PathBuf, absolute},
    sync::LazyLock,
};

use jarvis_contracts::LIMITS;
use jarvis_services::{Place, Role, Strata, files};
use jarvis_settings::{
    voices::{Engine, kokoro, of_engines},
    words::strip,
};
use jarvis_system::service;
use serde_json::{Map, Value, json};

use crate::{
    Stop,
    options::{Options, host},
    said,
};

/// The certificate authorities of the system (ADR 0070): a connection to a provider, a site or a model
/// server is trusted by them.
pub const AUTHORITIES: &str = "/etc/ssl/cert.pem";
/// How long a model server on another computer may take to answer a call at all.
const FAR_CONNECT_S: f64 = 2.0;
/// Parts of a word that name nothing, and values that are never masked.
const SHORTEST_SECRET: usize = 6;
const SHOWN: [&str; 4] = ["/", "/workspace", "/tmp", "/usr"];
/// Of this environment the page reader gets only these.
const OF_READER: [&str; 5] = ["HOME", "LANG", "PATH", "TZ", "XDG_RUNTIME_DIR"];
const NO_RELEASES: &str = "JARVIS_DISABLE_SITE_RELEASES";

macro_rules! contract {
    ($name:literal) => {
        // The file is part of the program, and tests read it.
        LazyLock::new(|| {
            let read =
                serde_json::from_str(include_str!(concat!("../../../contracts/", $name, ".json")));
            read.expect($name)
        })
    };
}

static PAGE: LazyLock<Value> = contract!("page");
static SIGN_IN: LazyLock<Value> = contract!("sign_in");
static CHOICES: LazyLock<Value> = contract!("choices");
static TEXTS: LazyLock<Value> = contract!("texts");
static PROMPT: LazyLock<Value> = contract!("prompt");
static PATTERNS: LazyLock<Value> = contract!("patterns");
static DOCTOR: LazyLock<Value> = contract!("doctor");
static LOGS: LazyLock<Value> = contract!("logs");

fn text(value: &Value) -> &str {
    value.as_str().unwrap_or_default()
}

/// A path as text; one that is none names no file here.
fn path(path: &Path) -> String {
    path.display().to_string()
}

/// The checkout whose environment `place` names.
pub fn checkout(place: &Place) -> PathBuf {
    let mut above = Path::new(&place.python).ancestors();
    above.nth(3).unwrap_or(Path::new("/")).to_owned()
}

/// What the program `name` has to speak.
pub fn protocol(name: &str) -> u64 {
    DOCTOR["programs"][name].as_u64().unwrap_or_default()
}

/// The settings, the place and the options a site is served with.
pub struct Known<'a> {
    pub options: &'a Options,
    pub place: &'a Place,
    pub values: &'a Map<String, Value>,
    /// The settings of somebody who set nothing.
    pub defaults: &'a Map<String, Value>,
    /// The key of the model server.
    pub key: &'a str,
}

impl Known<'_> {
    fn strata(&self) -> Strata {
        Strata::of(self.values, jarvis_services::Mode::Normal)
    }

    /// Where the model server is asked.
    fn model_address(&self) -> String {
        let set = text(&self.values["model"]["base_url"]);
        let strata = self.strata();
        if !set.is_empty() {
            return set.to_owned();
        }
        if strata.mode == Role::Remote {
            return strata.far_address();
        }
        let listen = match strata.listen.contains(':') {
            true => format!("[{}]", strata.listen),
            false => strata.listen.clone(),
        };
        format!("http://{listen}:{}/v1", strata.port)
    }

    /// The folder of the host's package, and in it that of the web server.
    fn package(&self) -> PathBuf {
        checkout(self.place).join("packages/jarvis-host")
    }

    /// The least severe lines to log.
    fn log_level(&self) -> String {
        let is_level = |name: &str| {
            let levels = LOGS["levels"].as_array();
            levels.is_some_and(|levels| levels.iter().any(|level| level == name))
        };
        let set = text(&self.values["logging"]["level"]).to_uppercase();
        let asked = env::var("JARVIS_LOG_LEVEL").unwrap_or_default();
        match strip(&asked).to_uppercase().as_str() {
            "WARN" => "WARNING".into(),
            "FATAL" => "CRITICAL".into(),
            name if is_level(name) => name.into(),
            _ => set,
        }
    }

    /// The tools the owner switched off, for everybody.
    fn denied(&self) -> BTreeSet<&str> {
        let classes = self.values["boundaries"]["classes"].as_object();
        let classes = classes.into_iter().flatten();
        classes
            .filter(|(_, class)| *class == "deny")
            .map(|(name, _)| name.as_str())
            .collect()
    }

    /// Each address of a file of the page, with the file and its type.
    fn assets(&self) -> Value {
        let folder = self.package().join("src/jarvis_host/webchat/ui");
        let mut assets = Map::new();
        let mut add = |address: String, name: &str, kind: &Value| {
            assets.insert(address, json!([path(&folder.join(name)), kind]));
        };
        for (address, file) in PAGE["files"].as_object().into_iter().flatten() {
            add(address.clone(), text(&file[0]), &file[1]);
        }
        let fonts = &PAGE["fonts"];
        let (starts, ends) = (text(&fonts["starts"]), text(&fonts["ends"]));
        for entry in fs::read_dir(&folder).into_iter().flatten().flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            if name.starts_with(starts) && name.ends_with(ends) {
                add(format!("/{name}"), &name, &fonts["type"]);
            }
        }
        let demos = &PAGE["demos"];
        // Those that come with Jarvis: a user's own have no sample on the page.
        for voice in kokoro().chain(of_engines(&json!({}))) {
            let prefix = match voice.engine {
                Engine::Kokoro => "",
                Engine::BlueTts => "bluetts_",
                _ => continue,
            };
            let name = format!("{}/{prefix}{}.mp3", text(&demos["folder"]), voice.id);
            add(format!("/{name}"), &name, &demos["type"]);
        }
        assets.into()
    }

    /// This computer's own paths, addresses and keys, longest first: no step shows them.
    fn private(&self) -> Vec<String> {
        let place = self.place;
        let mut found = BTreeSet::from([
            path(place.home()),
            path(&self.package()),
            place.state.clone(),
            place.config.clone(),
            format!("{}/jarvis-host", place.data_home),
        ]);
        let search = text(&self.values["research"]["searxng_url"]).to_owned();
        for url in [search, self.model_address()] {
            let address = url.split_once("://").map(|(_, rest)| rest);
            let address = address.and_then(|rest| rest.split(['/', '?', '#']).next());
            if let Some(address) = address.filter(|address| !address.is_empty()) {
                found.insert(address.to_owned());
                found.insert(url.trim_end_matches('/').to_owned());
            }
        }
        for name in ["strata.env", "strata-backend.env", "strata-remote.json"] {
            if let Ok(kept) = fs::read_to_string(format!("{}/{name}", place.state)) {
                found.insert(strip(&kept).to_owned());
            }
        }
        let is_shown = |value: &String| SHOWN.iter().any(|shown| shown.starts_with(&**value));
        found.retain(|value| value.chars().count() >= SHORTEST_SECRET && !is_shown(value));
        let mut found: Vec<String> = found.into_iter().collect();
        found.sort_by_key(|value| std::cmp::Reverse(value.chars().count()));
        found
    }

    /// The first packet for the page reader, and how it is started.
    fn reader(&self) -> Value {
        let environment: Map<String, Value> = OF_READER
            .into_iter()
            .filter_map(|name| Some((name.to_owned(), env::var(name).ok()?.into())))
            .collect();
        json!({
            "command": [self.place.python, "-I", "-m", "jarvis_host.reader"],
            "environment": environment,
            "first": {
                "log_level": self.log_level(),
                "research": self.values["research"],
                "tools": self.values["tools"],
                "denied": self.denied(),
                "browser": null,
            },
        })
    }

    fn model(&self) -> Value {
        let strata = self.strata();
        let is_far = strata.mode == Role::Remote;
        let patience = self.values["model"]["request_timeout_s"]
            .as_f64()
            .unwrap_or_default();
        let own = Some(&strata.tls_ca).filter(|own| is_far && !own.is_empty() && *own != ".");
        json!({
            "address": self.model_address(),
            "key": self.key,
            "patience_s": patience,
            "connect_s": if is_far { patience.min(FAR_CONNECT_S) } else { patience },
            "is_remote": is_far,
            "certificates": own.map_or(AUTHORITIES, String::as_str),
        })
    }

    /// Where the accounts are kept and how they sign in.
    fn accounts(&self) -> Result<Value, Stop> {
        let options = self.options;
        let file = |name: &str| path(&options.state.join(name));
        let known = |receipt: &Value| {
            let known = receipt["known"].as_object().into_iter().flatten();
            let known: Vec<String> = known
                .map(|(_, sentence)| regex_lite::escape(text(sentence)))
                .collect();
            let check = text(&PATTERNS["receipt_check"]);
            format!(r"(?:{}|{check})(?=\s|$)", known.join("|"))
        };
        let receipt = &TEXTS["receipt"];
        let site = format!("{}/sites/{{site}}/", options.origin);
        let (denied, values) = (self.denied(), self.values);
        let search = match denied.contains("web_search") {
            true => "",
            false => text(&values["research"]["searxng_url"]),
        };
        let voices = |engine: &str| {
            let set = values["audio"][engine]["voices"].as_object();
            let shown = |voice: &Value| json!({"accent": voice["accent"], "gender": voice["gender"], "about": voice["about"]});
            let set = set.into_iter().flatten();
            let set: Map<String, Value> = set
                .map(|(name, voice)| (name.clone(), shown(voice)))
                .collect();
            json!({ "voices": set })
        };
        let defaults = self.defaults;
        let usual = &defaults["persona"]["personality"];
        let spotify = options.spotify.then(|| {
            json!({
                "client_id": values["spotify"]["client_id"],
                "setting": defaults["spotify"],
                "stand_in": null,
            })
        });
        let (discord, google) = (&SIGN_IN["discord"], &SIGN_IN["google"]);
        Ok(json!({
            "profiles": file("profiles"),
            "access": file("access.sqlite3"),
            "consent": file("consent.sqlite3"),
            "devices": file("devices.sqlite3"),
            "usage": file("usage.sqlite3"),
            "artifacts": file("artifacts.sqlite3"),
            "slots": options.slots,
            "sites": {
                "file": file("sites.sqlite3"),
                "origin": options.origin,
                "policy": text(&PAGE["site_policy"]).replace("{source}", &site),
                "releases": env::var_os(NO_RELEASES).is_none_or(|set| set.is_empty()),
            },
            "shown": {
                "private": self.private(),
                "receipt_label": receipt["label"],
                "receipt": known(receipt),
            },
            "maintenance": file("maintenance"),
            "terms": PAGE["terms"],
            "limits": values["testers"],
            "settings": settings(),
            "profile": {
                "audio": {"bluetts": voices("bluetts"), "pockettts": voices("pockettts")},
                "usual": usual,
                "shown": PROMPT["persona"]["web"],
                "wait_s": self.place.save_wait.as_secs_f64(),
            },
            "diagnostics": {"search": search},
            "speech": {
                "socket": path(&service::socket("speech.sock")),
                "models": values["data_dir"],
                "audio": values["audio"],
            },
            "patterns": &*PATTERNS,
            "discord": provider(discord, options.discord.as_deref())?,
            "google": provider(google, options.google.as_deref())?,
            "certificates": AUTHORITIES,
            "discord_pictures": discord["pictures"],
            "google_issuers": google["issuers"],
            "google_pictures": google["pictures"],
            "user_agent": SIGN_IN["user_agent"],
            "model": self.model(),
            "research": {
                "denied": denied,
                "filters": format!("{}/web-filters.json", self.place.live_state()),
                "reader": self.reader(),
            },
            "spotify": spotify,
            "spotify_in_python": options.spotify && values["tools"]["spotify"] != "rust",
        }))
    }

    /// All of it. `tls` has the files of the certificate and its key.
    ///
    /// # Errors
    ///
    /// The credentials of a provider cannot be read.
    pub fn told(&self, tls: Option<&(PathBuf, PathBuf)>) -> Result<Value, Stop> {
        let options = self.options;
        let limit = |group, name| LIMITS.at(group).at(name).whole();
        let connections = limit("web_server", "connections")
            + limit("chat_socket", "in_all")
            + limit("listen", "in_all")
            + limit("wake_listen", "in_all");
        let hosts = [&options.origin, &options.loopback].map(|origin| {
            let address = origin.split_once("://").map_or("", |(_, address)| address);
            json!([address, origin])
        });
        let pictures = [
            &SIGN_IN["discord"]["pictures"],
            &SIGN_IN["google"]["pictures"],
        ]
        .map(text);
        let tls = match tls {
            None => None,
            Some((chain, key)) => {
                let whole = |file: &Path| absolute(file).unwrap_or_else(|_| file.to_owned());
                Some(json!({
                    "chain": path(&whole(chain)),
                    "key": path(&whole(key)),
                    "alt_svc": format!("h3=\":{}\"; ma=86400", options.port),
                }))
            }
        };
        Ok(json!({
            "protocol": DOCTOR["programs"]["jarvis-web"],
            "hosts": hosts,
            "page": options.page,
            "content_security_policy": text(&PAGE["policy"]).replace("{pictures}", &pictures.join(" ")),
            "permissions_policy": PAGE["permissions"],
            "assets": self.assets(),
            "connections": connections,
            "largest_body": limit("picture", "bytes"),
            "tls": tls,
            "log_level": self.log_level(),
            "accounts": if options.has_accounts() { self.accounts()? } else { Value::Null },
        }))
    }
}

/// What each setting of an account may be.
fn settings() -> Value {
    let mut settings = Map::new();
    for (name, values) in CHOICES["web_setting"].as_object().into_iter().flatten() {
        let values: Vec<Value> = match values {
            Value::Object(labelled) => labelled.keys().map(|value| value.clone().into()).collect(),
            values => values.as_array().cloned().unwrap_or_default(),
        };
        settings.insert(name.clone(), values.into());
    }
    let switches: Vec<&str> = match &CHOICES["web_switch"] {
        Value::Object(labelled) => labelled.keys().map(String::as_str).collect(),
        names => names.as_array().into_iter().flatten().map(text).collect(),
    };
    for name in switches.into_iter().filter(|name| *name != "handsFree") {
        settings.insert(name.to_owned(), json!([true, false]));
    }
    settings.into()
}

/// How people sign in with a provider, its secret included. The file is the owner's own, and private.
fn provider(about: &Value, file: Option<&Path>) -> Result<Value, Stop> {
    let Some(file) = file else {
        return Ok(Value::Null);
    };
    let read = || {
        let kept = files::read_private(file.to_str()?).ok()??;
        let mut kept: Value = serde_json::from_str(&kept).ok()?;
        let section = text(&about["section"]);
        if !section.is_empty() {
            kept = kept.get(section)?.clone();
        }
        let pattern = text(&PATTERNS[text(&about["client_id"])]);
        let client = kept["client_id"].as_str()?;
        let secret = kept["client_secret"].as_str()?;
        let pattern = regex_lite::Regex::new(&format!(r"\A(?:{pattern})\z")).ok()?;
        let fits = pattern.is_match(client) && !strip(secret).is_empty();
        fits.then(|| (client.to_owned(), secret.to_owned()))
    };
    let Some((client, secret)) = read() else {
        let about = [("provider", text(&about["called"]))];
        return Err(Stop::wrong(&said("credentials", &about)));
    };
    Ok(json!({
        "client_id": client,
        "client_secret": secret,
        "authorization_url": about["authorization_url"],
        "scope": about["scope"],
        "callback": about["callback"],
        "cookie": about["cookie"],
        "exchange_url": about["exchange_url"],
        "user_url": about["user_url"],
        "exchange": true,
    }))
}

/// The host of the site, for its certificate.
pub fn site_host(options: &Options) -> &str {
    host(&options.origin).unwrap_or("localhost")
}
