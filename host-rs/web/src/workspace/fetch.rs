//! `workspace_download`: one public file from the web into a new file of the request's own workspace.
//! `webchat/download.py` in Rust, with what `webchat/edits.py` checks of the file before.
//!
//! Nothing is on the disk before all of the file is here, and then it gets its name in one step. A stop
//! and that step decide between them which was first (`Name`), so what is told of a stopped one is true.

use std::{
    collections::BTreeSet,
    path::Path,
    sync::{Arc, Mutex, MutexGuard, OnceLock, PoisonError},
    time::Duration,
};

use jarvis_contracts::{Json, TEXTS};
use jarvis_tools_pc::{
    boundary::Boundary,
    failed::{Failed, Kind},
};
use jarvis_tools_web::{
    client::Client,
    page::{Gate, download},
    wire::Later,
};
use serde_json::{Map, Value};
use tokio::{
    task::{JoinHandle, spawn_blocking},
    time::timeout,
};
use unicode_normalization::is_nfc;

use super::{Done, LARGEST_FILE, Wrong, change};
use crate::{
    engine::{filter::one_site, shut::WORKSPACE},
    store::inside::Inside,
};

const SAID: Json = TEXTS.at("download");
const CHANGE: Json = TEXTS.at("file_change");
const LONGEST_ADDRESS: usize = 2048;
/// How long a stop waits for a file that is getting its name. A stopped request has three seconds for
/// its last words (`LAST_WORDS` of the turn).
const NAMES: Duration = Duration::from_secs(2);
/// What a sentence puts after an address.
const TRAILING: [char; 9] = ['.', ',', ';', ':', '!', '?', ')', ']', '}'];

/// Says why an address that no call named may not be reached, or "" for one that may.
pub trait Leaves: Send + Sync {
    fn why_not<'a>(&'a self, address: &'a str) -> Later<'a, String>;
}

/// What became of a call that has no file to show.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum How {
    /// Nothing was tried.
    Refused,
    Failed,
    /// The file may be there all the same.
    Uncertain,
}

#[derive(Debug, PartialEq)]
pub struct NotSaved {
    pub how: How,
    pub text: String,
    /// The reason in one word, as a tool's result has it, or "".
    pub reason: &'static str,
    /// Whether the words are of the files, where anyone can choose a name, and so are data.
    pub is_data: bool,
}

impl NotSaved {
    fn new(how: How, text: impl Into<String>, reason: &'static str) -> Self {
        Self {
            how,
            text: text.into(),
            reason,
            is_data: false,
        }
    }

    fn outside(failed: Failed) -> Self {
        let how = match failed.kind {
            Kind::Refused => How::Refused,
            _ => How::Failed,
        };
        Self {
            is_data: true,
            ..Self::new(how, failed.text, "")
        }
    }

    fn of_file(wrong: &Wrong) -> Self {
        let (how, why) = match wrong {
            Wrong::Value | Wrong::TooLarge => (How::Refused, "refused"),
            Wrong::Busy => (How::Refused, "busy"),
            _ => (How::Uncertain, "unconfirmed"),
        };
        Self::new(how, CHANGE.at(why).words(), "")
    }

    /// A stop came first, so there is no file.
    pub fn stopped() -> Self {
        Self::new(How::Refused, SAID.at("stopped").words(), "cancelled")
    }

    fn not_exact() -> Self {
        Self::new(How::Refused, CHANGE.at("not_exact").words(), "target")
    }
}

/// What the turn did for this very call before it. Nothing is fetched unless each is so.
#[derive(Clone, Copy, Debug)]
pub struct Before {
    /// The gate let the user's words have it (`gate/src/web/allow.rs`).
    pub is_allowed: bool,
    /// The request has look-ups left, and the call took its place among the actions (`Beside::barred`).
    pub is_counted: bool,
}

/// What a request may fetch, and where it may write. What the caller must have asked or done before
/// is in here too, so that nobody can forget it.
pub struct Fetch<'a> {
    pub before: Before,
    /// The connections of the request's account alone (`Client::keeping`).
    pub client: &'a Client,
    /// Asked about each site on the way that nobody judged yet.
    pub leaves: &'a dyn Leaves,
    /// Whether the web filter judged this call's address, or an allowed search listed it
    /// (`filter::leaving`). If not, `leaves` is asked about it first.
    pub is_judged: bool,
    /// Whether outside text or a namesake named this file, by its path in the workspace
    /// (`workspace_source` in Python). The turn knows what the request has read.
    pub is_named_outside: &'a (dyn Fn(&str) -> bool + Send + Sync),
    /// Whether the user asked for it now: it was not scheduled, and no text from outside asked.
    pub is_asked: bool,
    /// The user's own words in this request.
    pub words: &'a str,
    /// The address of a search result by the number it was listed under in this chat.
    pub listed: &'a (dyn Fn(u64) -> Option<String> + Send + Sync),
    /// The workspace of the request's account, where it is mounted here.
    pub root: &'a Path,
    /// What the request holds that workspace by. A write that is under way when the request ends keeps
    /// it until it is over.
    pub held: Arc<dyn Send + Sync>,
    /// The profile's rules for its files, with every folder named as the sandbox has it.
    pub boundary: &'a Boundary,
}

impl Fetch<'_> {
    /// Does one call, whose arguments are as the tool describes them, until its file is being saved.
    /// Until then, dropping the future stops it.
    pub async fn begin(&self, args: &Map<String, Value>) -> Result<Saving, NotSaved> {
        let asked = args.get("path").and_then(Value::as_str).unwrap_or_default();
        if !(self.before.is_allowed && self.before.is_counted) {
            let said = SAID.at("not_ready").words();
            return Err(NotSaved::new(How::Refused, said, "blocked"));
        }
        let path = self.target(asked).await?;
        if (self.is_named_outside)(&path) {
            let said = CHANGE.at("named_outside").words();
            return Err(NotSaved::new(How::Refused, said, "target"));
        }
        let address = self.address(args)?;
        // Before anything leaves for a file that could not be kept.
        let path = change::saved(&path).map_err(|wrong| NotSaved::of_file(&wrong))?;
        let data = self.data(&address).await?;
        let size = data.len().to_string();
        let name = Name::default();
        let (gives, root, held) = (name.clone(), self.root.to_owned(), self.held.clone());
        let works = spawn_blocking(move || {
            let _held = held;
            save(&root, &path, &data, &gives)
        });
        let said = SAID.at("saved").words();
        let said = said.replace("{size}", &size).replace("{path}", asked);
        Ok(Saving { name, works, said })
    }

    /// The path below the workspace, which must be exactly what was asked for.
    async fn target(&self, asked: &str) -> Result<String, NotSaved> {
        let judged = self.boundary.writable_by_name(asked);
        let judged = judged.map_err(NotSaved::outside)?;
        let workspace = Path::new(WORKSPACE);
        let path = judged.strip_prefix(workspace).ok().and_then(Path::to_str);
        let path = path.filter(|_| {
            // Two slashes before it make another path; more or fewer are one.
            let is_other = asked.starts_with("//") && !asked.starts_with("///");
            !is_other && judged == workspace.join(asked) && is_nfc(asked)
        });
        let path = path.ok_or_else(NotSaved::not_exact)?.to_owned();
        let (root, below) = (self.root.to_owned(), path.clone());
        let has_link = spawn_blocking(move || has_link(&root, &below)).await;
        match has_link {
            Ok(Ok(false)) => Ok(path),
            Ok(Ok(true)) => Err(NotSaved::not_exact()),
            _ => Err(NotSaved::of_file(&Wrong::Io)),
        }
    }

    /// One the user wrote, or a result of a search in this chat.
    fn address(&self, args: &Map<String, Value>) -> Result<String, NotSaved> {
        let no = |why| NotSaved::new(How::Refused, SAID.at(why).words(), "");
        if !self.is_asked {
            return Err(no("not_asked"));
        }
        let url = args.get("url").filter(|url| !url.is_null());
        match (url, args.get("result")) {
            (None, Some(result)) => {
                let found = result.as_u64().and_then(self.listed);
                let found = found.filter(|address| !address.is_empty());
                found.ok_or_else(|| no("no_result"))
            }
            (Some(Value::String(url)), None)
                if url.chars().count() <= LONGEST_ADDRESS && is_written(self.words, url) =>
            {
                Ok(url.clone())
            }
            _ => Err(no("not_given")),
        }
    }

    async fn data(&self, address: &str) -> Result<Vec<u8>, NotSaved> {
        let way = Way {
            leaves: self.leaves,
            seen: Mutex::default(),
        };
        if self.is_judged {
            way.sees(address);
        }
        let data = if way.may_open(address).await {
            download(self.client, address, LARGEST_FILE, &way)
                .await
                .ok()
        } else {
            None
        };
        let (_, why) = way
            .seen
            .into_inner()
            .unwrap_or_else(PoisonError::into_inner);
        if !why.is_empty() {
            return Err(NotSaved::new(How::Refused, why, "blocked"));
        }
        data.ok_or_else(|| NotSaved::new(How::Failed, SAID.at("failed").words(), ""))
    }
}

/// Asks before a redirect leaves the sites that were allowed so far.
struct Way<'a> {
    leaves: &'a dyn Leaves,
    /// Those sites, and why another may not be reached.
    seen: Mutex<(BTreeSet<String>, String)>,
}

impl Way<'_> {
    fn seen(&self) -> MutexGuard<'_, (BTreeSet<String>, String)> {
        self.seen.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Takes the site of an address for allowed.
    fn sees(&self, address: &str) {
        self.seen().0.insert(one_site(address));
    }
}

impl Gate for Way<'_> {
    fn may_open<'a>(&'a self, address: &'a str) -> Later<'a, bool> {
        Box::pin(async move {
            let site = one_site(address);
            if !site.is_empty() && self.seen().0.contains(&site) {
                return true;
            }
            let why = self.leaves.why_not(address).await;
            if why.is_empty() {
                self.sees(address);
                return true;
            }
            self.seen().1 = why;
            false
        })
    }
}

/// Whether the file gets its name. Whoever asks first decides it: the thread that saves, or a stop.
#[derive(Clone, Default)]
struct Name(Arc<OnceLock<bool>>);

impl Name {
    fn is_given(&self, gives: bool) -> bool {
        *self.0.get_or_init(|| gives)
    }
}

/// A file that is all here and is being saved. Dropping this stops it, as far as that can be.
pub struct Saving {
    name: Name,
    works: JoinHandle<Done<()>>,
    /// What the model hears of a file that is saved.
    said: String,
}

impl Saving {
    /// How it ended. A `stop` that comes before the file has its name ends it at once. After that it
    /// is told as it ended.
    pub async fn end(mut self, stop: impl Future<Output = ()>) -> Result<String, NotSaved> {
        let done = tokio::select! {
            biased;
            done = &mut self.works => Some(done),
            () = stop => {
                if !self.name.is_given(false) {
                    return Err(NotSaved::stopped());
                }
                timeout(NAMES, &mut self.works).await.ok()
            }
        };
        match done {
            Some(Ok(Ok(()))) => Ok(std::mem::take(&mut self.said)),
            Some(Ok(Err(wrong))) => Err(NotSaved::of_file(&wrong)),
            _ => Err(NotSaved::of_file(&Wrong::Io)),
        }
    }
}

impl Drop for Saving {
    fn drop(&mut self) {
        self.name.is_given(false);
    }
}

fn save(root: &Path, path: &str, data: &[u8], name: &Name) -> Done<()> {
    if name.0.get() == Some(&false) {
        return Err(Wrong::Io); // which nobody hears
    }
    let is_stopped = || !name.is_given(true);
    change::create_unless(&Inside::root(root)?, path, data, is_stopped).map(drop)
}

/// Whether a part of the path is a link now. Saving follows none in any case.
fn has_link(root: &Path, path: &str) -> std::io::Result<bool> {
    let mut folder = Inside::root(root)?;
    for part in path.split('/') {
        if folder.has_link(part) {
            return Ok(true);
        }
        let Ok(below) = folder.step(part) else {
            break; // nothing is below it, or saving says what is wrong
        };
        folder = below;
    }
    Ok(false)
}

/// Whether the user wrote this very address, with or without what the sentence put after it.
fn is_written(words: &str, address: &str) -> bool {
    let is_end = |letter: char| {
        letter.is_whitespace()
            || ('\u{1c}'..='\u{1f}').contains(&letter)
            || matches!(letter, '<' | '>' | '"' | '\'' | '`')
    };
    let mut rest = words;
    while let Some(at) = rest.find(['h', 'H']) {
        rest = &rest[at..];
        let is = |name: &&str| {
            let start = rest.get(..name.len());
            start.is_some_and(|start| start.eq_ignore_ascii_case(name))
        };
        let name = ["https://", "http://"].iter().find(|name| is(name));
        let end = name.and_then(|name| {
            let after = &rest[name.len()..];
            let length = after.find(is_end).unwrap_or(after.len());
            (length > 0).then_some(name.len() + length)
        });
        let Some(end) = end else {
            rest = &rest[1..];
            continue;
        };
        let (found, after) = rest.split_at(end);
        if address == found || address == found.trim_end_matches(TRAILING) {
            return true;
        }
        rest = after;
    }
    false
}

#[cfg(test)]
mod tests {
    use std::{
        fs, io,
        net::{IpAddr, SocketAddr},
        os::unix::fs::symlink,
    };

    use base64::{Engine as _, prelude::BASE64_STANDARD};
    use jarvis_system::folder::Private;
    use jarvis_tools_web::wire::{Opened, Secure, Wire};
    use serde_json::json;
    use tokio::{
        io::{AsyncReadExt as _, AsyncWriteExt as _, DuplexStream, duplex},
        time::{Duration, Instant, sleep, timeout},
    };

    use super::*;

    /// What the network was asked, and what it still answers.
    struct Net {
        hosts: Value,
        turns: Mutex<Map<String, Value>>,
        seen: Arc<Mutex<Seen>>,
    }

    struct Seen {
        answers: Vec<Value>,
        sent: Vec<String>,
    }

    fn lock<T>(of: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
        of.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn list(value: &Value) -> Vec<Value> {
        value.as_array().cloned().unwrap_or_default()
    }

    fn text(value: &Value) -> &str {
        value.as_str().unwrap_or_default()
    }

    impl Net {
        fn new(hosts: &Value, answers: &Value) -> Arc<Self> {
            let seen = Seen {
                answers: list(answers),
                sent: Vec::new(),
            };
            Arc::new(Self {
                hosts: hosts.clone(),
                turns: Mutex::default(),
                seen: Arc::new(Mutex::new(seen)),
            })
        }
    }

    impl Wire for Net {
        fn resolve<'a>(&'a self, host: &'a str, _: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
            let turns = list(&self.hosts[host]);
            let mut all = lock(&self.turns);
            let turn = all.get(host).and_then(Value::as_u64).unwrap_or_default();
            all.insert(host.to_owned(), (turn + 1).into());
            let last = turns.len().saturating_sub(1);
            let turn = turns.get(last.min(usize::try_from(turn).unwrap_or(last)));
            let found = turn.map(list).unwrap_or_default();
            let found = found.iter().filter_map(|ip| text(ip).parse().ok());
            let found: Vec<IpAddr> = found.collect();
            Box::pin(async move {
                if found.is_empty() {
                    return Err(io::ErrorKind::NotFound.into());
                }
                Ok(found)
            })
        }

        fn open<'a>(
            &'a self,
            _: SocketAddr,
            _: Option<Secure<'a>>,
        ) -> Later<'a, io::Result<Opened>> {
            let mut seen = lock(&self.seen);
            let is_refused = seen
                .answers
                .first()
                .is_some_and(|next| next["refuse"].is_string());
            if is_refused {
                seen.answers.remove(0);
            }
            let seen = self.seen.clone();
            Box::pin(async move {
                if is_refused {
                    return Err(io::ErrorKind::ConnectionRefused.into());
                }
                let (ours, theirs) = duplex(1 << 16);
                tokio::spawn(answer(theirs, seen));
                Ok(Opened {
                    stream: Box::new(ours),
                    http2: false,
                })
            })
        }
    }

    async fn answer(mut stream: DuplexStream, seen: Arc<Mutex<Seen>>) {
        loop {
            let mut head = Vec::new();
            while !head.ends_with(b"\r\n\r\n") {
                let Ok(byte) = stream.read_u8().await else {
                    return;
                };
                head.push(byte);
            }
            let head = String::from_utf8_lossy(&head).into_owned();
            let path = head.split(' ').nth(1).unwrap_or_default();
            let named = |name: &str| {
                let mut lines = head.lines().filter_map(|line| line.split_once(": "));
                let line = lines.find(|(line, _)| line.eq_ignore_ascii_case(name));
                line.map(|(_, value)| value.to_owned())
            };
            assert_eq!(named("cookie"), None);
            let answer = {
                let mut seen = lock(&seen);
                let host = named("host").unwrap_or_default();
                seen.sent.push(format!("{host} {path}"));
                if seen.answers.is_empty() {
                    return; // which the test sees by what was sent
                }
                seen.answers.remove(0)
            };
            let is_last = answer["raw"].is_string() || answer["headers"]["Connection"] == "close";
            if say(&mut stream, &answer).await.is_err() || is_last {
                return;
            }
        }
    }

    async fn say(stream: &mut DuplexStream, answer: &Value) -> io::Result<()> {
        let pause = answer["every"][1].as_f64().unwrap_or_default();
        let size = usize::try_from(answer["every"][0].as_u64().unwrap_or(1 << 16)).unwrap_or(1);
        if let Some(raw) = answer["raw"].as_str() {
            for some in raw.as_bytes().chunks(size) {
                sleep(Duration::from_secs_f64(pause)).await;
                stream.write_all(some).await?;
            }
            return Ok(());
        }
        let part = match answer["base64"].as_str() {
            Some(part) => BASE64_STANDARD.decode(part).map_err(io::Error::other)?,
            None => text(&answer["text"]).into(),
        };
        let repeat = usize::try_from(answer["repeat"].as_u64().unwrap_or(1)).unwrap_or(1);
        let mut head = format!(
            "HTTP/1.1 {} X\r\nContent-Length: {}\r\n",
            answer["status"],
            part.len() * repeat
        );
        for (name, value) in answer["headers"].as_object().into_iter().flatten() {
            head += &format!("{name}: {}\r\n", text(value));
        }
        stream.write_all((head + "\r\n").as_bytes()).await?;
        for _ in 0..repeat {
            for some in part.chunks(size) {
                sleep(Duration::from_secs_f64(pause)).await;
                stream.write_all(some).await?;
            }
        }
        Ok(())
    }

    /// Why each closed address is closed, and which were asked about.
    struct Closed {
        why: Value,
        met: Mutex<Vec<String>>,
    }

    impl Leaves for Closed {
        fn why_not<'a>(&'a self, address: &'a str) -> Later<'a, String> {
            lock(&self.met).push(address.to_owned());
            Box::pin(async move { text(&self.why[address]).to_owned() })
        }
    }

    fn lay(root: &Path, files: &Value) -> io::Result<()> {
        for (name, content) in files.as_object().into_iter().flatten() {
            let path = root.join(name);
            fs::create_dir_all(path.parent().unwrap_or(root))?;
            match content {
                Value::Null => fs::create_dir(path)?,
                Value::Object(link) => {
                    let to = text(&link["to"]).replace(WORKSPACE, &root.to_string_lossy());
                    symlink(to, path)?;
                }
                content => fs::write(path, text(content))?,
            }
        }
        Ok(())
    }

    fn held(root: &Path, folder: &Path, all: &mut Map<String, Value>) -> io::Result<()> {
        let mut entries: Vec<_> = fs::read_dir(folder)?.collect::<io::Result<_>>()?;
        entries.sort_by_key(std::fs::DirEntry::path);
        for entry in entries {
            let (path, kind) = (entry.path(), entry.file_type()?);
            let below = path.strip_prefix(root).unwrap_or(&path);
            let name = below.to_string_lossy().into_owned();
            if kind.is_symlink() {
                let to = fs::read_link(&path)?.to_string_lossy().into_owned();
                let to = to.replace(&*root.to_string_lossy(), WORKSPACE);
                all.insert(name, json!({"to": to}));
            } else if kind.is_dir() {
                all.insert(name, Value::Null);
                held(root, &path, all)?;
            } else if entry.metadata()?.len() < 1000 {
                let content: String = fs::read(&path)?.into_iter().map(char::from).collect();
                all.insert(name, content.into());
            } else {
                all.insert(name, entry.metadata()?.len().into());
            }
        }
        Ok(())
    }

    /// A workspace with what a case has in it, and its network.
    struct Place {
        folder: Private,
        net: Arc<Net>,
        client: Client,
        closed: Closed,
        boundary: Boundary,
        listed: Value,
        before: Before,
        is_judged: bool,
        /// The file that outside text named.
        outside: &'static str,
        held: Arc<()>,
    }

    impl Place {
        fn new(hosts: &Value, case: &Value) -> io::Result<Self> {
            let folder = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
            let at = folder.path();
            for name in ["route", "fib_trie"] {
                fs::write(at.join(name), "")?;
            }
            fs::create_dir(at.join("workspace"))?;
            lay(&at.join("workspace"), &case["files"])?;
            let net = Net::new(hosts, &case["answers"]);
            let deny = list(&case["deny"]);
            Ok(Self {
                client: Client::new(net.clone(), at),
                net,
                closed: Closed {
                    why: case["closed"].clone(),
                    met: Mutex::default(),
                },
                boundary: Boundary {
                    home: "/home/me".into(),
                    read_roots: vec![WORKSPACE.into()],
                    write_roots: vec![WORKSPACE.into()],
                    deny: deny.iter().map(|name| text(name).to_owned()).collect(),
                    workspace: Some(WORKSPACE.into()),
                    opens_every_name: true,
                    ..Boundary::default()
                },
                listed: case["listed"].clone(),
                before: Before {
                    is_allowed: true,
                    is_counted: true,
                },
                is_judged: true,
                outside: "",
                held: Arc::default(),
                folder,
            })
        }

        async fn run(&self, case: &Value) -> Result<String, NotSaved> {
            let listed = |at: u64| {
                let found = self.listed.get(at.to_string())?;
                Some(text(found).to_owned())
            };
            let fetch = Fetch {
                before: self.before,
                is_judged: self.is_judged,
                is_named_outside: &|path| path == self.outside,
                held: self.held.clone(),
                client: &self.client,
                leaves: &self.closed,
                is_asked: case["asked"] != false,
                words: text(&case["words"]),
                listed: &listed,
                root: &self.folder.path().join("workspace"),
                boundary: &self.boundary,
            };
            let saving = fetch
                .begin(case["args"].as_object().unwrap_or(&Map::new()))
                .await?;
            saving.end(std::future::pending()).await
        }

        fn held(&self) -> io::Result<Value> {
            let root = self.folder.path().join("workspace");
            let mut all = Map::new();
            held(&root, &root, &mut all)?;
            Ok(all.into())
        }
    }

    fn told(said: Result<String, NotSaved>) -> Value {
        match said {
            Ok(text) => json!({"how": "done", "text": text}),
            Err(no) => {
                let how = format!("{:?}", no.how).to_lowercase();
                let mut told = json!({"how": how, "text": no.text});
                if !no.reason.is_empty() {
                    told["reason"] = no.reason.into();
                }
                if no.is_data {
                    told["is_data"] = true.into();
                }
                told
            }
        }
    }

    /// The cases that Python is held to as well. `JARVIS_DOWNLOAD_CASES` names a file with others.
    #[tokio::test(start_paused = true)]
    async fn a_download_is_saved_whole_or_not_at_all() -> anyhow::Result<()> {
        let mut cases = include_str!("../../../../contracts/cases/web_downloads.json").to_owned();
        if let Some(others) = std::env::var_os("JARVIS_DOWNLOAD_CASES") {
            cases = fs::read_to_string(others)?;
        }
        let all: Value = serde_json::from_str(&cases)?;
        let mut otherwise = Vec::new();
        for case in &list(&all["cases"]) {
            let place = Place::new(&all["hosts"], case)?;
            let began = Instant::now();
            let mut found = told(place.run(case).await);
            if let Some(most) = case["took"].as_u64() {
                found["took"] = (began.elapsed().as_secs() > most).into();
            }
            let mut expected = case["expect"].clone();
            found["files"] = place.held()?;
            if expected.get("files").is_none() {
                expected["files"] = case.get("files").cloned().unwrap_or_else(|| json!({}));
            }
            if case["took"].is_u64() {
                expected["took"] = false.into();
            }
            let mut left = expected["left"].as_u64().unwrap_or_default();
            if case["late"] == true {
                // Python looks at the name only once it has the file.
                expected["sent"] = Value::Null;
                left = list(&case["answers"]).len() as u64;
            }
            expected["left"] = left.into();
            let seen = lock(&place.net.seen);
            for (name, seen) in [("sent", &seen.sent), ("met", &lock(&place.closed.met))] {
                found[name] = json!(seen);
                if expected[name].is_null() {
                    expected[name] = json!([]);
                }
            }
            found["left"] = seen.answers.len().into();
            if found != expected {
                otherwise.push(format!("{}: {found} is not {expected}", case["about"]));
            }
        }
        assert!(otherwise.is_empty(), "\n{}", otherwise.join("\n"));
        Ok(())
    }

    const HERON: &str = "https://a.example/bird.bin";

    fn asks(answers: &Value) -> Value {
        json!({
            "words": HERON,
            "args": {"url": HERON, "path": "new/bird.bin"},
            "answers": answers,
        })
    }

    fn hosts() -> Value {
        json!({"a.example": [["93.184.215.14"]]})
    }

    #[tokio::test(start_paused = true)]
    async fn a_request_that_is_stopped_leaves_nothing() -> anyhow::Result<()> {
        let slow = json!([{"status": 200, "headers": {}, "text": "birds", "every": [1, 1]}]);
        let case = asks(&slow);
        let place = Place::new(&hosts(), &case)?;
        let stopped = timeout(Duration::from_secs(3), place.run(&case)).await;
        assert!(stopped.is_err());
        assert_eq!(lock(&place.net.seen).sent.len(), 1);
        assert_eq!(place.held()?, json!({}));
        Ok(())
    }

    #[test]
    fn what_was_stopped_before_it_is_saved_is_not_saved() -> anyhow::Result<()> {
        let place = Place::new(&hosts(), &json!({}))?;
        let root = place.folder.path().join("workspace");
        let stopped = Name::default();
        assert!(!stopped.is_given(false));
        assert_eq!(save(&root, "bird.bin", b"bird", &stopped), Err(Wrong::Io));
        assert_eq!(place.held()?, json!({}));
        assert_eq!(save(&root, "bird.bin", b"bird", &Name::default()), Ok(()));
        assert_eq!(place.held()?, json!({"bird.bin": "bird"}));
        Ok(())
    }

    #[tokio::test(start_paused = true)]
    async fn a_stop_is_told_what_became_of_the_file() {
        let unsure = NotSaved::of_file(&Wrong::Io);
        assert_eq!(unsure.how, How::Uncertain);
        let saved = || Ok("Saved.".to_owned());
        let busy = NotSaved::of_file(&Wrong::Busy);
        // Whether it was getting its name, how long that took, how it ended, and what is told.
        for (is_named, took, ended, told) in [
            (false, 1, Ok(()), Err(NotSaved::stopped())),
            (true, 1, Ok(()), saved()),
            (true, 1, Err(Wrong::Busy), Err(busy)),
            (true, 60, Ok(()), Err(unsure)),
        ] {
            let name = Name::default();
            if is_named {
                assert!(name.is_given(true));
            }
            let works = tokio::spawn(async move {
                sleep(Duration::from_secs(took)).await;
                ended
            });
            let saving = Saving {
                name: name.clone(),
                works,
                said: "Saved.".to_owned(),
            };
            let began = Instant::now();
            assert_eq!(saving.end(async {}).await, told);
            assert_eq!(name.is_given(true), is_named);
            assert!(began.elapsed() <= NAMES);
            assert!(is_named || began.elapsed().is_zero());
        }
    }

    const BIRD: &str = r#"[{"status": 200, "headers": {}, "text": "bird"}]"#;

    #[tokio::test]
    async fn nothing_is_fetched_that_the_turn_did_not_clear() -> anyhow::Result<()> {
        let case = asks(&serde_json::from_str(BIRD)?);
        for (is_allowed, is_counted) in [(false, true), (true, false)] {
            let mut place = Place::new(&hosts(), &case)?;
            place.before = Before {
                is_allowed,
                is_counted,
            };
            assert_eq!(told(place.run(&case).await)["how"], "refused");
            assert!(lock(&place.net.seen).sent.is_empty());
        }
        Ok(())
    }

    #[tokio::test]
    async fn a_file_that_outside_text_named_is_not_made() -> anyhow::Result<()> {
        let case = asks(&serde_json::from_str(BIRD)?);
        let mut place = Place::new(&hosts(), &case)?;
        place.outside = "new/bird.bin";
        let told = told(place.run(&case).await);
        assert_eq!(told["text"], CHANGE.at("named_outside").words());
        assert_eq!(told["reason"], "target");
        assert!(lock(&place.net.seen).sent.is_empty());
        assert_eq!(place.held()?, json!({}));
        Ok(())
    }

    #[tokio::test]
    async fn an_address_that_nobody_judged_is_judged_first() -> anyhow::Result<()> {
        let mut case = asks(&serde_json::from_str(BIRD)?);
        for why in ["", "Not that one."] {
            case["closed"] = json!({HERON: why});
            let mut place = Place::new(&hosts(), &case)?;
            place.is_judged = false;
            let told = told(place.run(&case).await);
            assert_eq!(*lock(&place.closed.met), [HERON]);
            assert_eq!(lock(&place.net.seen).sent.is_empty(), !why.is_empty());
            if why.is_empty() {
                assert_eq!(told["how"], "done");
            } else {
                assert_eq!(
                    told,
                    json!({"how": "refused", "text": why, "reason": "blocked"})
                );
            }
        }
        Ok(())
    }

    #[tokio::test]
    async fn a_request_that_ends_while_its_file_is_written_keeps_the_workspace_till_then()
    -> anyhow::Result<()> {
        let case = asks(&serde_json::from_str(BIRD)?);
        let place = Arc::new(Place::new(&hosts(), &case)?);
        let folder = place.folder.path().join("workspace/new");
        fs::create_dir(&folder)?;
        let other = fs::File::open(&folder)?;
        other.lock()?;
        let running = tokio::spawn({
            let place = place.clone();
            async move { place.run(&case).await }
        });
        let until = |is_so: &dyn Fn() -> bool| {
            let is_so = is_so();
            async move {
                sleep(Duration::from_millis(5)).await;
                is_so
            }
        };
        let is_written = || fs::read_dir(&folder).is_ok_and(|names| names.count() > 0);
        while !until(&is_written).await {}
        running.abort();
        assert!(running.await.is_err());
        assert_eq!(Arc::strong_count(&place.held), 2);
        drop(other);
        while !until(&|| Arc::strong_count(&place.held) == 1).await {}
        assert_eq!(place.held()?, json!({"new": null}));
        Ok(())
    }

    /// A command that still runs could put one there while the file is on its way.
    #[test]
    fn a_link_that_comes_later_is_not_followed() -> anyhow::Result<()> {
        let place = Place::new(
            &hosts(),
            &json!({"files": {"new": {"to": "/workspace/../out"}}}),
        )?;
        let out = place.folder.path().join("out");
        fs::create_dir(&out)?;
        let root = place.folder.path().join("workspace");
        let go = Name::default();
        assert_eq!(save(&root, "new/bird.bin", b"bird", &go), Err(Wrong::Io));
        assert_eq!(fs::read_dir(out)?.count(), 0);
        Ok(())
    }

    /// Nothing here says where a link of this computer leads.
    #[tokio::test]
    async fn a_refusal_tells_nothing_of_this_computer() -> anyhow::Result<()> {
        let place = Place::new(&hosts(), &json!({}))?;
        let outside = place.folder.path().join("link");
        symlink("/usr", &outside)?;
        for (asked, shown) in [
            (
                outside.to_string_lossy().into_owned(),
                outside.to_string_lossy(),
            ),
            ("../proc/self/exe".into(), "/proc/self/exe".into()),
        ] {
            let case = json!({"words": HERON, "args": {"url": HERON, "path": asked}});
            let no = place.run(&case).await.err();
            let said = no.map(|no| no.text).unwrap_or_default();
            assert_eq!(
                said,
                format!("{shown} is outside the folders that may be written to.")
            );
        }
        Ok(())
    }

    #[test]
    fn only_an_address_the_user_wrote_is_theirs() {
        for (words, address, holds) in [
            ("see http://a.example/x.", "http://a.example/x.", true),
            ("see http://a.example/x.", "http://a.example/x", true),
            ("see http://a.example/x.", "http://a.example/", false),
            ("https://", "https://", false),
            ("hhttp://a.example", "http://a.example", true),
            ("http://a.example/é)", "http://a.example/é", true),
            ("http://a.example\u{a0}b", "http://a.example", true),
            ("http://a.example\u{1f}b", "http://a.example", true),
            ("ftp://a.example", "ftp://a.example", false),
            ("a.example", "https://a.example", false),
        ] {
            assert_eq!(is_written(words, address), holds, "{words} {address}");
        }
    }
}
