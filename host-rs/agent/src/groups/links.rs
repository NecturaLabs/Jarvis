//! What the web, browser and media tools of one conversation share (`web/ops.py` and
//! `web/outgoing.py`): which addresses somebody gave, what the user wrote, the process that reads pages,
//! and the answers to what a look-up asks back.
//!
//! The toolbox has the record of the links and decides by it. Here is only what it was not told yet, and
//! the record as it last said it.

use std::{
    any::Any,
    collections::{BTreeMap, HashMap},
    env,
    path::PathBuf,
    sync::{
        Arc, LazyLock, Mutex, MutexGuard, OnceLock, PoisonError, Weak,
        mpsc::{Sender, channel},
    },
    time::{Duration, Instant},
};

use base64::{Engine as _, prelude::BASE64_STANDARD};
use jarvis_gate::Args;
use jarvis_outgoing::{Given, canonical};
use jarvis_pictures::{MANY_SIDE, PC_PIXELS, PICTURE, SHOWN_SIDE, Wrong, prepare_within};
use jarvis_program::{log, words::fill};
use jarvis_reader::{Question, Reader, Told};
use jarvis_records::bytes;
use jarvis_services::{Place, builds::find};
use jarvis_system::scope::Stop;
use jarvis_toolbox::{Call, Toolbox};
use jarvis_tools_web::{address::site_of, wire::Later};
use rustix::time::{ClockId, clock_gettime};
use serde::Deserialize as _;
use serde_json::{Map, Value, json};
use tokio::time::timeout;

use super::shown;
use crate::{
    notes,
    tool::{Answer, Answers, Asked, Desk, Failed, GATE, How, OWN, nobody},
};

/// For a program that hangs: each step of a look-up has a limit of its own.
const WITHIN: Duration = Duration::from_secs(90);
/// How long the reader may take for a page that it has, or one that it fetches itself.
const READ: Duration = Duration::from_secs(60);
/// ... and beyond the time that it was told to have for the browser.
const LONGER: Duration = Duration::from_secs(15);
/// The record never changes hands, so that it is always this one.
const CONVERSATION: &str = "1";
const FULL_SIDE: u32 = PICTURE.at("side").whole() as u32;
/// What the reader gets of this program's environment.
const KEPT: [&str; 4] = ["LANG", "PATH", "TZ", "XDG_RUNTIME_DIR"];

const MEMORIES: usize = jarvis_contracts::MEMORY
    .at("ranking")
    .at("search_hits")
    .whole();

pub static WEB: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../../contracts/web.json")).expect("its words")
});

/// Words of `contracts/web.json`.
pub fn say(part: &str, what: &str, with: &[(&str, &str)]) -> String {
    let words = &WEB["said"][part][what];
    fill(words.as_str().unwrap_or_default(), with)
}

pub fn text<'a>(args: &'a Args, name: &str) -> &'a str {
    args.get(name).and_then(Value::as_str).unwrap_or_default()
}

fn lock<T>(of: &Mutex<T>) -> MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The arguments of a call that name or hold an address with a secret in it, or a secret.
pub fn withheld(tool: &str, args: &Args) -> Vec<String> {
    let rules = &WEB["outgoing"];
    let names = |of: &'static Value| {
        of.as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
    };
    let is_mixed = |name: &str| names(&rules["mixed_arguments"]).any(|mixed| mixed == name);
    let hides = |name: &&str| {
        let text = text(args, name);
        !text.is_empty() && jarvis_outgoing::hides(text, !is_mixed(name))
    };
    let names = names(&rules["arguments"][tool]);
    names.filter(hides).map(str::to_owned).collect()
}

/// A result as the audit log may hold it.
pub fn kept(text: &str) -> String {
    let most = GATE["compared"]["audited"].as_u64().unwrap_or_default();
    jarvis_outgoing::without_secrets(text, usize::try_from(most).unwrap_or(usize::MAX))
}

/// Where this Jarvis keeps what lasts until the user logs out.
pub fn runtime(place: &Place) -> PathBuf {
    let given = env::var_os("XDG_RUNTIME_DIR").map(PathBuf::from);
    let given = given.filter(|folder| folder.is_absolute());
    let own = || format!("/run/user/{}", rustix::process::getuid().as_raw()).into();
    let folder = given.unwrap_or_else(own).join("jarvis-host");
    if place.sandbox {
        folder.join("sandbox")
    } else {
        folder
    }
}

/// Says of each address why it may not be reached, or nothing when it may.
pub type Leaves = Arc<dyn Fn(&[String]) -> Vec<String> + Send + Sync>;

/// What the links of one request in Jarvis Web go by.
pub struct OfWeb {
    /// The record of the chat's links, as the requests before left it.
    pub record: Value,
    /// Asks the server, which judges what leaves for a tester.
    pub leaves: Leaves,
    /// How the reader is started, and where its packages lie.
    pub reader: Vec<String>,
    pub packages: String,
}

#[derive(Default)]
struct Known {
    /// Addresses that the toolbox was not told of yet.
    given: Given,
    /// The user's own words, the newest.
    words: String,
    /// Whether text of the web is in the conversation.
    has_web: bool,
    /// The record as the toolbox last told it, and which change of it that was.
    record: Value,
    seen: u64,
    /// The pages that a verification screen stood in the place of in the browser.
    challenges: Vec<String>,
}

pub struct Links {
    /// What the toolbox knows the conversation by. No other one has it.
    pub session: String,
    known: Mutex<Known>,
    /// How the reader is started, and the reader once it was needed.
    told: Told,
    reader: OnceLock<Reader>,
    /// The program that drives a browser.
    pub browser: Option<PathBuf>,
    shown: PathBuf,
    /// Judges what is reached, in Jarvis Web alone.
    leaves: Option<Leaves>,
}

impl Links {
    pub fn new(values: &Map<String, Value>, place: &Place) -> Self {
        let program = find("agent-browser", place);
        let of = |name: &str| values.get(name).cloned().unwrap_or_default();
        let files = runtime(place).join("browser");
        let command = [&*place.python, "-I", "-m", "jarvis_host.reader"];
        let mut environment: HashMap<_, _> = KEPT
            .iter()
            .filter_map(|name| Some(((*name).to_owned(), env::var(name).ok()?)))
            .collect();
        environment.insert("HOME".into(), place.home().display().to_string());
        let first = json!({
            "log_level": log::level(),
            "research": of("research"),
            "tools": of("tools"),
            "denied": [],
            "browser": program.as_ref().map(|program| json!({"program": program, "files": files})),
        });
        let name = bytes::random::<16>().map(|random| bytes::hex(&random));
        Self {
            session: format!("web-{}", name.expect("Linux gives random bytes")),
            known: Mutex::default(),
            told: Told::new(command.map(str::to_owned).to_vec(), environment, first),
            reader: OnceLock::new(),
            browser: program,
            shown: shown::folder(place),
            leaves: None,
        }
    }

    /// Those of a request in Jarvis Web.
    pub fn of_web(values: &Map<String, Value>, place: &Place, web: OfWeb) -> Self {
        let links = Self::new(values, place);
        let known = Known {
            has_web: web.record["web"] == true,
            record: web.record,
            ..Known::default()
        };
        Self {
            known: Mutex::new(known),
            told: links
                .told
                .started_as(web.reader, ("PYTHONPATH".into(), web.packages)),
            leaves: Some(web.leaves),
            ..links
        }
    }

    pub fn is_of_web(&self) -> bool {
        self.leaves.is_some()
    }

    /// The record of the links as it is now.
    pub fn record(&self) -> Value {
        lock(&self.known).record.clone()
    }

    /// The addresses that somebody gave since the toolbox was last asked, as digests.
    pub fn unsaid_given(&self) -> (Vec<String>, bool) {
        let known = lock(&self.known);
        let given = known.given.newest().into_iter().map(str::to_owned);
        (given.collect(), known.has_web)
    }

    /// Why each address may not be reached. Without anybody who judges, each may.
    pub fn leaves(&self, addresses: &[String]) -> Vec<String> {
        let judged = self.leaves.as_ref().map(|leaves| leaves(addresses));
        judged.unwrap_or_else(|| vec![String::new(); addresses.len()])
    }

    /// Notes that a verification screen stood in the place of these pages.
    pub fn challenged(&self, addresses: [&str; 2]) {
        let mut known = lock(&self.known);
        for address in addresses.into_iter().filter(|address| !address.is_empty()) {
            let address = canonical(address, false);
            if !known.challenges.contains(&address) {
                known.challenges.push(address);
            }
        }
    }

    /// The links of the mode before.
    pub fn before(memory: Arc<dyn Any + Send + Sync>) -> Option<Arc<Self>> {
        memory.downcast().ok()
    }

    // --- what was given -------------------------------------------------------------------------

    /// Hears the user's own words, and the addresses in them.
    pub fn heard(&self, words: &str) {
        let known = &mut *lock(&self.known);
        known.given.read(words);
        if words.is_empty() || known.words.contains(words) {
            return;
        }
        known.words += "\n";
        known.words += words;
        let most = GATE["compared"]["kept"].as_u64().unwrap_or_default();
        let most = usize::try_from(most).unwrap_or(usize::MAX);
        if let Some((from, _)) = known.words.char_indices().nth_back(most - 1) {
            known.words.drain(..from);
        }
    }

    /// Notes an address that this server made itself, which is no secret to it.
    pub fn made(&self, address: &str) {
        lock(&self.known).given.read(address);
    }

    /// Hears what a file, a command or a preview showed. Once text of the web is in the conversation, a
    /// page could have had the model write an address there and read it back.
    pub fn gave(&self, text: &str) {
        let known = &mut *lock(&self.known);
        if !known.has_web {
            known.given.read(text);
        }
    }

    /// Notes where an open page is or a link of it goes, and the addresses in its texts.
    pub fn found(&self, address: &str, texts: &[&str], is_preview: bool) {
        let known = &mut *lock(&self.known);
        if is_preview && known.has_web {
            return;
        }
        known.has_web |= !is_preview;
        known.given.add(address);
        texts.iter().for_each(|text| known.given.read(text));
    }

    /// Whether the user wrote exactly `text`, on its own and not within a longer word.
    pub fn says(&self, asked: &Asked<'_>, text: &str) -> bool {
        self.heard(&own_words(asked));
        let known = lock(&self.known);
        let stands = |(at, _): (usize, &str)| {
            let before = known.words[..at].chars().next_back();
            let after = known.words[at + text.len()..].chars().next();
            !before.into_iter().chain(after).any(char::is_alphanumeric)
        };
        // One may begin within another, which `match_indices` leaves out.
        let starts = known.words.char_indices();
        let mut found = starts.filter(|(at, _)| known.words[*at..].starts_with(text));
        !text.is_empty() && found.any(|(at, _)| stands((at, text)))
    }

    /// The address of a result that a search listed.
    pub fn listed(&self, number: &Value) -> Option<String> {
        let known = lock(&self.known);
        let rows = known.record["listed"]["items"].as_array()?;
        let row = rows.iter().find(|row| row[0] == *number)?;
        row[1].as_str().map(str::to_owned)
    }

    fn is_blocked(&self, address: &str) -> bool {
        let site = site_of(address);
        let known = lock(&self.known);
        let blocked = known.record["blocked"].as_array();
        blocked.is_some_and(|blocked| blocked.iter().any(|one| *one == *site))
    }

    /// What was learned since the last call, as the toolbox takes it.
    fn news(&self) -> Value {
        let mut known = lock(&self.known);
        let given = std::mem::take(&mut known.given);
        json!({
            "conversation": CONVERSATION,
            "seen": known.seen,
            "given": given.newest(),
            "web": known.has_web,
            "challenges": known.challenges,
        })
    }

    /// Has the next call say again what this one may not have got to say.
    fn unsaid(&self, given: &Value) {
        let mut known = lock(&self.known);
        let given = given.as_array().into_iter().flatten();
        let given = given.filter_map(Value::as_str).chain(known.given.newest());
        known.given = Given::restored(given.collect::<Vec<_>>());
    }

    /// Takes the links of an answer over, unless a newer one came.
    fn take(&self, said: &mut Value) {
        let Some(links) = said.as_object_mut().and_then(|said| said.remove("links")) else {
            return;
        };
        let (mut known, revision) = (lock(&self.known), links["revision"].as_u64());
        if let Some(revision) = revision.filter(|revision| *revision > known.seen) {
            known.seen = revision;
            known.record = links["record"].clone();
            known.has_web |= known.record["web"] == true;
        }
    }

    // --- calls ----------------------------------------------------------------------------------

    /// What a look-up must know of the settings and the request.
    fn setting(&self, asked: &Asked<'_>) -> Value {
        let (desk, moment) = (asked.desk, asked.moment);
        let research = &desk.values["research"];
        let headroom = WEB["answers"]["headroom"].as_u64().unwrap_or_default();
        let headroom = usize::try_from(headroom).unwrap_or_default();
        let request = &moment.request;
        let mine = mine(desk);
        let mut web = clock(&desk.values);
        let more = json!({
            "service": research["searxng_url"],
            "results": research["results"],
            "page_chars": page_chars(desk, headroom),
            "read_ahead": research["read_ahead"],
            "read_first": research["read_first"],
            "comments": research["reddit_comments"],
            "checks_sources": self.is_of_web(),
            "knows_given": true,
            "offers_browser": desk.offered.iter().any(|name| name == "browser_open"),
            "browses": self.browses(desk),
            "asks": self.is_of_web(),
            "outside": is_after_outside(asked),
            "words": request.owner(),
            "hears": !own_words(asked).is_empty(),
            "mine": [mine["name"], mine["birthday"], mine["about"]],
        });
        web.extend(more.as_object().into_iter().flatten().map(owned));
        json!({"links": self.news(), "web": web})
    }

    /// Whether a page that gives nothing is read in the browser.
    fn browses(&self, desk: &Desk) -> bool {
        self.browser.is_some() && desk.values[section(desk)]["browser"] == true
    }

    /// Has the toolbox answer a look-up. `Ok` is what it said of one that went well, with the pictures
    /// for the model.
    pub fn look_up(
        self: &Arc<Self>,
        asked: &Asked<'_>,
        name: &str,
        args: Value,
    ) -> Result<(Value, Vec<(String, String)>), Failed> {
        let setting = self.setting(asked);
        let given = setting["links"]["given"].clone();
        let (first, answered) = channel();
        let seen = Arc::default();
        let desk = asked.desk;
        if TURNS_PAGES.contains(&name) {
            let links = self.clone();
            desk.toolbox
                .tasks()
                .spawn(async move { links.reader().warm() });
        }
        let asks = LooksUp {
            links: self.clone(),
            toolbox: Arc::downgrade(&desk.toolbox),
            stop: desk.stop.clone(),
            request: desk.request.clone(),
            until: asked.moment.until,
            state: desk.place.state.clone().into(),
            seen: Arc::clone(&seen),
            first,
        };
        let (links, news) = (self.clone(), given.clone());
        let over = move |answer| match answer {
            Answer::Said(mut said) => links.take(&mut said),
            Answer::NotTaken | Answer::Unknown => links.unsaid(&news),
        };
        let answer = desk.look_up_first(
            name,
            args,
            setting,
            WITHIN,
            &self.session,
            asks,
            &answered,
            over,
        );
        let said = answer.and_then(|answer| answer.read(&down(name)));
        let mut said = said.inspect_err(|_| self.unsaid(&given))?;
        self.take(&mut said);
        said["engines"]
            .as_array()
            .into_iter()
            .flatten()
            .for_each(note_engines);
        if said["ok"] == true {
            let seen = std::mem::take(&mut *lock(&seen));
            return Ok((said, seen.into_values().collect()));
        }
        let of = |name: &str| said[name].as_str().unwrap_or_default();
        Err(if said["refused"].is_null() {
            let origin = if of("origin") == "web" { "web" } else { OWN };
            Failed::new(How::Failed, of("text")).said_by(origin, of("note"))
        } else {
            Failed::new(How::Refused, of("text"))
        })
    }

    /// The address to open for one that the model wrote, or for a call that names a page by `result` or
    /// `url`: a given one in its one spelling. One that holds a secret and that nobody gave is refused.
    pub fn address(self: &Arc<Self>, asked: &Asked<'_>, named: Value) -> Result<String, Failed> {
        let (said, _) = self.look_up(asked, "web_address", named)?;
        Ok(said["text"].as_str().unwrap_or_default().to_owned())
    }

    // --- the reader of pages --------------------------------------------------------------------

    /// The reader. Its lines go where those of the toolbox do, whatever request started it.
    pub fn reader(&self) -> &Reader {
        let made = || Reader::logging(self.told.clone(), log::place());
        self.reader.get_or_init(made)
    }

    /// Asks it something about one page.
    async fn read(
        &self,
        question: &Question<'_>,
        data: Option<&[u8]>,
        within: Duration,
    ) -> anyhow::Result<(Value, Vec<u8>)> {
        let reader = self.reader();
        let (mut talk, lease) = reader.ask(question).await?;
        let blocked = |said: Value| {
            let addresses = said["reaches"].as_array().into_iter().flatten();
            let addresses = addresses.map(|address| address.as_str().unwrap_or_default());
            let addresses: Vec<_> = addresses.map(str::to_owned).collect();
            let mut whys = self.leaves(&addresses);
            for (address, why) in addresses.iter().zip(&mut whys) {
                if address.is_empty() || self.is_blocked(address) {
                    *why = "refused".into();
                }
            }
            json!({"why": whys})
        };
        let answer = async {
            if let Some(data) = data {
                talk.say_whole(&json!({}), data).await?;
            }
            talk.whole(blocked).await
        };
        match timeout(within, answer).await {
            Ok(answer) => answer,
            Err(late) => {
                reader.leave(&lease);
                Err(late.into())
            }
        }
    }

    /// The bytes of a picture, which the toolbox fetched or leaves to the reader.
    async fn picture(&self, request: &str, asked: &Value) -> Result<Vec<u8>, String> {
        if let Some(data) = asked["data"].as_str() {
            return Ok(BASE64_STANDARD.decode(data).unwrap_or_default());
        }
        let question = Question::Fetch {
            request,
            url: asked["url"].as_str().unwrap_or_default(),
            picture: true,
        };
        let unread = || say("page", "unread", &[]);
        let (said, data) = self.read(&question, None, READ).await.map_err(|error| {
            unanswered(&error);
            unread()
        })?;
        match said["why"].as_str() {
            Some(why) => Err(why.into()),
            None => Ok(data),
        }
    }
}

fn unanswered(error: &anyhow::Error) {
    let kind = error
        .downcast_ref::<std::io::Error>()
        .map(std::io::Error::kind);
    let line = "The reader of pages did not answer";
    log::Event::new(log::Level::Warning, "program.refused", line)
        .code("program", "jarvis-reader")
        .error(kind.map_or_else(|| "NoAnswer".into(), |kind| format!("{kind:?}")))
        .write();
}

/// Logs which engines of a search gave results and which did not answer, so that one that refuses this
/// PC is seen before all do.
fn note_engines(engines: &Value) {
    let names = |of: &str| {
        let names = engines[of].as_array().into_iter().flatten();
        let names = names.filter_map(Value::as_str);
        let names: Vec<_> = names.map(|name| name.replace(' ', "-")).collect();
        if names.is_empty() {
            "none".into()
        } else {
            names.join(",")
        }
    };
    log::Event::new(log::Level::Info, "web.search.answered", "A search ended")
        .code("answered", names("answered"))
        .code("silent", names("silent"))
        .write();
}

/// What the reader answered, or null.
fn said(answer: anyhow::Result<(Value, Vec<u8>)>) -> Value {
    let answer = answer.inspect_err(unanswered);
    answer.map(|(said, _)| said).unwrap_or_default()
}

fn owned((name, value): (&String, &Value)) -> (String, Value) {
    (name.clone(), value.clone())
}

/// The channel's part of the settings.
pub fn section(desk: &Desk) -> &'static str {
    match desk.channel {
        jarvis_operations::Channel::Chat => "chat",
        jarvis_operations::Channel::Voice => "agent",
    }
}

/// The characters of a page that are given at once.
pub fn page_chars(desk: &Desk, headroom: usize) -> usize {
    let room = desk.limits.tool_text_chars.saturating_sub(headroom);
    let set = desk.values["research"]["page_chars"].as_u64();
    let set = set.and_then(|set| usize::try_from(set).ok());
    match desk.channel {
        jarvis_operations::Channel::Chat => room,
        jarvis_operations::Channel::Voice => set.map_or(room, |set| set.min(room)),
    }
}

/// The time, and how the user has it said.
fn clock(values: &Map<String, Value>) -> Map<String, Value> {
    let now = jiff::ZonedDateTime::now();
    let since = Duration::try_from(clock_gettime(ClockId::Boottime)).unwrap_or_default();
    let clock = json!({
        "now": now.timestamp().as_microsecond(),
        "ahead": now.offset().seconds(),
        "twelve_hour": values["clock"]["twelve_hour"],
        "uptime": since.as_secs_f64(),
    });
    clock.as_object().cloned().unwrap_or_default()
}

/// The user's details as the file has them now: an earlier call may have changed them. The last good ones
/// when it cannot be read.
fn mine(desk: &Desk) -> Value {
    let now = desk.place.settings().ok();
    let now = now.map(|now| now.values["owner"].clone());
    now.unwrap_or_else(|| desk.values["owner"].clone())
}

/// Whether text from outside may steer what is sent now.
fn is_after_outside(asked: &Asked<'_>) -> bool {
    let request = &asked.moment.request;
    request.foreign || !request.outside.is_empty()
}

/// What the toolbox must know to tell the time or the weather of a place, and what is said without an
/// answer.
pub fn of_a_place(asked: &Asked<'_>) -> (Value, String) {
    let values = &asked.desk.values;
    let set = &values["weather"];
    let point = &set["coordinates"];
    let is_set = point.as_array().is_some_and(|point| !point.is_empty());
    let mut setting = Value::Object(clock(values));
    setting["home"] = json!({
        "place": set["place"],
        "point": if is_set { point } else { &Value::Null },
    });
    for name in ["temperature_unit", "wind_unit"] {
        setting[name] = set[name].clone();
    }
    // The name of a place may leave this PC.
    setting["outside"] = is_after_outside(asked).into();
    let missing = format!(
        "{}. {}",
        say("weather", "down", &[]),
        say("step", "no_retry", &[])
    );
    (setting, missing)
}

/// The user's own words of the request. A scheduled one has the model's.
fn own_words(asked: &Asked<'_>) -> String {
    let request = &asked.moment.request;
    if request.scheduled {
        String::new()
    } else {
        request.owner()
    }
}

/// The look-ups that have the reader turn pages into text. It gets ready while they are fetched.
const TURNS_PAGES: [&str; 2] = ["web_read", "web_search"];

/// What is said of a look-up that has no answer.
fn down(name: &str) -> String {
    match name {
        "web_read" => {
            let slow = say("page", "slow", &[]);
            say("answers", "unread", &[("why", &slow)])
        }
        "reddit_read" => say("reddit", "down", &[]),
        "web_address" => say("page", "unread", &[]),
        _ => say("search", "down", &[]),
    }
}

/// A picture that the model sees, by its place among those of the call.
type Seen = Mutex<BTreeMap<u64, (String, String)>>;

/// Answers what one look-up asks back.
struct LooksUp {
    links: Arc<Links>,
    /// Not the toolbox itself, which would have to end within its own work.
    toolbox: Weak<Toolbox>,
    stop: Stop,
    request: String,
    until: Instant,
    state: PathBuf,
    seen: Arc<Seen>,
    first: Sender<Value>,
}

impl LooksUp {
    async fn page(&self, asked: &Value) -> Value {
        let of = |name: &str| asked[name].as_str().unwrap_or_default();
        let data = asked["data"].as_str();
        let data = data.map(|data| BASE64_STANDARD.decode(data).unwrap_or_default());
        let question = if data.is_some() {
            Question::Page {
                request: &self.request,
                url: of("url"),
                kind: of("kind"),
                content_type: of("content_type"),
            }
        } else {
            Question::Fetch {
                request: &self.request,
                url: of("url"),
                picture: false,
            }
        };
        said(self.links.read(&question, data.as_deref(), READ).await)
    }

    async fn browse(&self, asked: &Value) -> Value {
        let left = self.until.saturating_duration_since(Instant::now());
        let question = Question::Browse {
            request: &self.request,
            url: asked["url"].as_str().unwrap_or_default(),
            left: left.as_secs_f64(),
        };
        said(self.links.read(&question, None, left + LONGER).await)
    }

    /// The texts of the few memories that share the most words with a query. Memories that cannot be read
    /// are none: a search never fails over it.
    async fn memories(&self, query: &str) -> Value {
        let call = Call {
            request: self.request.clone(),
            session: self.links.session.clone(),
            name: "memory".into(),
            args: json!({
                "path": self.state.join("memory.sqlite"),
                "language": notes::language(&self.state.join("persona.json")),
                "do": "search",
                "words": query,
                "limit": MEMORIES,
                "offset": 0,
            }),
            setting: Value::Null,
        };
        let begun = self
            .toolbox
            .upgrade()
            .map(|toolbox| toolbox.begin(call, &self.stop, nobody()));
        let said = match begun {
            Some(running) => running.await.unwrap_or_default(),
            None => Value::Null,
        };
        let Some(rows) = said["memories"].as_array() else {
            let line = "Long-term memory could not be read for the check of a search";
            log::Event::new(log::Level::Warning, "agent.memory.unread", line).write();
            return json!([]);
        };
        rows.iter().map(|row| row[1].clone()).collect()
    }

    /// Makes a picture of what a site sent.
    async fn made(
        &self,
        asked: &Value,
        name: &str,
        side: u32,
    ) -> Result<Result<jarvis_pictures::Picture, String>, String> {
        let bytes = self.links.picture(&self.request, asked).await?;
        let name = asked[name].as_str().unwrap_or_default().to_owned();
        let made = tokio::task::spawn_blocking(move || prepare_within(&bytes, PC_PIXELS, side));
        let made = made.await.unwrap_or(Err(Wrong::Broken));
        Ok(made.map_err(|wrong| wrong.words_of(&name, PC_PIXELS)))
    }

    async fn see(&self, asked: &Value) -> Value {
        let side = if asked["at_full_size"] == true {
            FULL_SIDE
        } else {
            MANY_SIDE
        };
        match self.made(asked, "name", side).await.flatten() {
            Err(why) => json!({"why": why}),
            Ok(picture) => {
                let address = data_url(picture.mime, &picture.bytes);
                let name = asked["name"].as_str().unwrap_or_default().to_owned();
                let number = asked["number"].as_u64().unwrap_or_default();
                lock(&self.seen).insert(number, (name, address));
                json!({"size": [picture.width, picture.height]})
            }
        }
    }

    async fn show(&self, asked: &Value) -> Value {
        match self.made(asked, "title", SHOWN_SIDE).await {
            Err(why) => json!({"unfetched": why}),
            Ok(Err(why)) => json!({"unfit": why}),
            Ok(Ok(picture)) => match shown::keep(&self.links.shown, &picture) {
                Err(error) => json!({"unkept": reason(&error)}),
                Ok(path) => json!({"shown": {
                    "path": path,
                    "width": picture.width,
                    "height": picture.height,
                }}),
            },
        }
    }
}

pub fn data_url(mime: &str, data: &[u8]) -> String {
    format!("data:{mime};base64,{}", BASE64_STANDARD.encode(data))
}

/// What the system says of an error, without its number.
pub fn reason(error: &std::io::Error) -> String {
    let words = error.to_string();
    let end = words.find(" (os error").unwrap_or(words.len());
    words[..end].to_owned()
}

impl Answers for LooksUp {
    fn look_up<'a>(&'a self, about: &'a str, asked: Value) -> Later<'a, Value> {
        Box::pin(async move {
            match about {
                "links" if self.links.is_of_web() => json!({"record": self.links.record()}),
                "links" => json!({"record": {}}),
                "reaches" => {
                    let addresses = Vec::deserialize(&asked["addresses"]).unwrap_or_default();
                    let links = self.links.clone();
                    // The answer comes from another program.
                    let whys = tokio::task::spawn_blocking(move || links.leaves(&addresses));
                    json!({"why": whys.await.unwrap_or_default()})
                }
                "page" => self.page(&asked).await,
                "browse" => self.browse(&asked).await,
                "memories" => {
                    let query = asked["query"].as_str().unwrap_or_default();
                    json!({"kept": self.memories(query).await})
                }
                "see" => self.see(&asked).await,
                "show" => self.show(&asked).await,
                _ => Value::Null,
            }
        })
    }

    fn tell(&self, mut said: Value) {
        if said["about"] == "answered" {
            let _ = self.first.send(said["said"].take());
        }
    }
}

#[cfg(test)]
mod tests {
    use std::path::Path;

    use jarvis_settings::folders::Folders;

    use super::*;

    #[test]
    fn an_address_that_the_toolbox_may_not_have_got_is_said_again() {
        let folder = tempfile::tempdir().unwrap();
        let folders = Folders {
            home: folder.path().into(),
            config: folder.path().join("config"),
            state: folder.path().join("state"),
            data: folder.path().join("data"),
        };
        let place = Place::new(&folders, false, Path::new("/usr/bin/python3")).unwrap();
        let links = Links::new(&Map::new(), &place);
        let given = |news: &Value| news["given"].as_array().unwrap().len();
        links.heard("Read https://birds.example/tides");
        let news = links.news();
        assert_eq!((given(&news), given(&links.news())), (1, 0));
        links.heard("and https://birds.example/herons");
        links.unsaid(&news["given"]);
        assert_eq!(given(&links.news()), 2);
        // Once text of the web is there, only the server's own addresses are known without a doubt.
        links.found("https://birds.example/tides", &[], false);
        links.news();
        links.gave("https://birds.example/from-a-file");
        assert_eq!(given(&links.news()), 0);
        links.made("https://chat.example/sites/bay/");
        assert_eq!(given(&links.news()), 1);
    }
}
