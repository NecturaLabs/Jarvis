//! Runs the calls that the server hands over, and says what came of each.
//!
//! Calls run in the order they come, one at a time, as each may change what the next one finds. Only
//! neighbouring look-ups run side by side. Those that begin together are all decided first, so what one of
//! them reads never counts against another.

use std::{
    collections::{HashMap, HashSet},
    panic::{AssertUnwindSafe, catch_unwind},
    path::Path,
    sync::{Arc, Mutex, MutexGuard, PoisonError, mpsc::Receiver},
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

use jarvis_agent::{
    audit::{Audit, rules},
    calls::{THINKS, thinks_harder},
    gate::{caught, logged, steered},
    groups::{self, Links, OfWeb},
    limits::{Limits, Thinking},
    tool::{Asked, Desk, Done, Failed, Given, Group, How, Moment, Once, is_trusted, reported},
};
use jarvis_contracts::{Json, TEXTS};
use jarvis_engine::inert;
use jarvis_gate::{Args, Request, digest};
use jarvis_operations::{Channel, Operation};
use jarvis_records::bytes;
use jarvis_system::scope::Stop;
use jarvis_toolbox::Toolbox;
use jarvis_tools_web::wire::Wire;
use serde_json::{Map, Value, json};

use super::{
    Profile,
    edits::Edits,
    inbox::Inbox,
    record::{Call, Record, WRITERS},
    refused::{No, Why},
    settings::{self, First},
    shown::Shown,
    sites::Sites,
    state,
};
use crate::engine::turn::heard::again;

const GATE: Json = Json::new(include_str!("../../../../contracts/gate.json"));
const WEB: Json = Json::new(include_str!("../../../../contracts/operations/index.json")).at("web");
/// The engine runs these beside its own files and commands, or answers them itself.
const ENGINES: [&str; 9] = WEB.at("engine_has").list();
/// What the engine calls a tool whose own name it keeps for itself.
const RENAMED: [(&str, &str); 1] = WEB.at("renamed").pairs();
const GIVES_ADDRESSES: [&str; 2] = GATE.at("origins").at("gives_addresses").list();
const STOPPED: &str = GATE.at("web").at("refused").at("cancelled").words();
const UNKNOWN: &str = TEXTS.at("tools").at("unknown").words();
const SITES: &str = "site_manage";
const LISTS: &str = "artifact_list";
const STYLE: &str = "set_persona";
const DOWNLOADS: &str = "workspace_download";
const SEARCHES: [&str; 2] = ["web_search", "reddit_search"];
/// Failures of one kind of search in a row, after which there is no other.
const MOST_FAILED: u32 = 3;
/// Without a limit of the server's.
const NO_LIMIT: Duration = Duration::from_secs(86_400);
/// The most look-ups side by side.
const BESIDE: usize = 8;
/// How long a document may take. Each step of one has limits of its own.
const DOCUMENT: Duration = Duration::from_secs(600);
/// What a document that was made is said to be, before the report on it. The user has it in Files.
const MADE: &str = "Created in Files. ";
/// The characters of a tool's name that the audit log keeps.
const NAMED: usize = 80;

/// What a request's tools reach.
pub struct Ground {
    pub wire: Arc<dyn Wire>,
    /// How the reader of pages is started, and where its packages lie.
    pub reader: Vec<String>,
    pub packages: String,
}

/// What the look-ups of a request share.
struct Told {
    /// The tools whose first note was given.
    introduced: HashSet<String>,
    thinking: Option<Thinking>,
    shown: Shown,
    /// How often in a row a search failed.
    failed: HashMap<String, u32>,
}

/// The tools of one request.
struct Host {
    profile: Profile,
    version: String,
    /// The chat, which a search of the earlier ones leaves out.
    session: String,
    toolbox: Arc<Toolbox>,
    groups: Vec<Box<dyn Group>>,
    links: Arc<Links>,
    limits: Limits,
    offered: Vec<String>,
    audit: Audit<'static>,
    salt: Vec<u8>,
    once: Arc<Once>,
    inbox: Arc<Inbox>,
    told: Mutex<Told>,
}

/// A call that may run.
struct Ready {
    tool: usize,
    args: Args,
    digest: String,
    moment: Moment,
    desk: Desk,
}

/// What became of a call that was decided.
enum Decided {
    /// It does not run, and that is its result. With the tool, if there is one.
    Not(Option<usize>, Box<Done>),
    Runs(Box<Ready>),
}

/// A look-up for a thread of its own.
struct Beside {
    id: String,
    name: String,
    given: Args,
    decided: Decided,
}

/// Does what the server asks for, one line after the other.
pub struct Work {
    host: Arc<Host>,
    record: Record,
    sites: Sites,
    request: Request,
    marks: Value,
    messages: u64,
    has_acted: bool,
    /// The state of the artifact that is being shown.
    showing: Option<String>,
    under_way: Vec<JoinHandle<()>>,
    decided: Vec<Beside>,
}

fn lock<T>(held: &Mutex<T>) -> MutexGuard<'_, T> {
    held.lock().unwrap_or_else(PoisonError::into_inner)
}

fn known_as(given: &str) -> &str {
    let known = RENAMED.iter().find(|(_, renamed)| *renamed == given);
    known.map_or(given, |(name, _)| name)
}

fn text<'a>(value: &'a Value, name: &str) -> &'a str {
    value[name].as_str().unwrap_or_default()
}

fn cancelled() -> Done {
    Done::not(STOPPED, "cancelled")
}

/// The document tools, which the toolbox does whole.
fn document(asked: &Asked<'_>, root: &str) -> Result<Done, Failed> {
    let setting = json!({
        "workspace": root,
        "until": jarvis_system::until::Until::after(DOCUMENT / 2),
    });
    let unverified = TEXTS.at("document").at("unverified").words();
    let (name, args) = (&asked.tool.name, json!(asked.args));
    let nobody = jarvis_agent::tool::Nobody;
    let answer = asked
        .desk
        .ask(name, args, setting, DOCUMENT, "documents", nobody);
    let said = answer.done(unverified)?;
    Ok(match said["done"].as_str() {
        Some(report) => Done {
            has_acted: true,
            ..Done::of(format!("{MADE}{report}"))
        },
        None => Done::not(unverified, ""),
    })
}

impl Host {
    fn tool(&self, at: usize) -> &Operation {
        &self.profile.tools[at]
    }

    fn group(&self, name: &str) -> Option<&dyn Group> {
        let group = self.groups.iter().find(|group| group.has(name));
        group.map(Box::as_ref)
    }

    /// Whether a call of this tool may run beside its neighbours.
    fn runs_beside(&self, name: &str) -> bool {
        let tool = self.profile.tools.iter().find(|tool| tool.name == name);
        tool.is_some_and(|tool| tool.concurrent)
            && ![&ENGINES[..], &WRITERS, &[LISTS]].concat().contains(&name)
            && !name.starts_with("browser_")
    }

    fn desk(&self, stop: Stop) -> Desk {
        Desk {
            toolbox: self.toolbox.clone(),
            place: self.profile.place.clone(),
            values: self.profile.values.clone(),
            limits: self.limits.clone(),
            channel: Channel::Chat,
            is_service: false,
            offered: self.offered.clone(),
            version: self.version.clone(),
            session: self.session.clone(),
            request: self.audit.request.clone(),
            stop,
        }
    }

    /// What does the work of a call, as its group or this program knows it.
    fn does(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        match self.group(&asked.tool.name) {
            Some(group) => caught(|| group.run(asked)),
            None => caught(|| document(asked, self.profile.root())),
        }
    }

    /// The same for a search, which is given up once it failed too often in a row.
    fn looked_up(&self, asked: &Asked<'_>) -> Result<Done, No> {
        let name = &*asked.tool.name;
        if !SEARCHES.contains(&name) {
            return Ok(self.does(asked)?);
        }
        let failed = |told: &Told| told.failed.get(name).copied().unwrap_or_default();
        if failed(&lock(&self.told)) >= MOST_FAILED {
            let words = "Search failed repeatedly. Report the gap or use another permitted source.";
            return Err(No::refused(words, ""));
        }
        // Others may be under way, so nothing is held meanwhile.
        let done = self.does(asked);
        let mut told = lock(&self.told);
        let now = match &done {
            Ok(done) if done.is_ok => 0,
            Err(no) if matches!(no.how, How::Refused | How::Nudged | How::Uncertain) => {
                return Ok(done?);
            }
            _ => failed(&told) + 1,
        };
        // Once it is given up it stays so.
        if failed(&told) < MOST_FAILED {
            told.failed.insert(name.into(), now);
        }
        drop(told);
        Ok(done?)
    }

    /// A call that failed, as the model reads it. The audit log gets why.
    fn failed(&self, no: No, asked: &Asked<'_>, digest: &str) -> Done {
        let how = match no.why {
            Why::Failed => How::Failed,
            Why::Refused | Why::Review => How::Refused,
            Why::Uncertain => How::Uncertain,
            Why::Stopped => How::Stopped,
            Why::Broken => How::Broken,
        };
        let what = match (how, self.group(&asked.tool.name)) {
            (How::Uncertain, Some(group)) => group.summary(asked),
            (How::Uncertain, None) => asked.tool.summary(asked.args).unwrap_or_default(),
            _ => String::new(),
        };
        let failed = Failed::new(how, no.text).said_by(&no.origin, no.note);
        let mut told = reported(&failed, &what);
        if matches!(how, How::Failed | How::Refused) {
            let usual = if how == How::Refused {
                "denied"
            } else {
                "failed"
            };
            let category = if no.category.is_empty() {
                usual
            } else {
                no.category
            };
            told.done.category = category.into();
            if how == How::Refused || category == "blocked" {
                told.event = "tool_blocked";
            }
        }
        let (field, words) = told.field;
        let line = json!({"op": asked.tool.name, "action": digest, field: words});
        self.audit.record(told.event, line);
        told.done
    }

    /// Notes what a call brought.
    fn ran(&self, tool: &Operation, digest: &str, mut done: Done) -> Done {
        let line = json!({"op": tool.name, "action": digest, "ok": done.is_ok});
        self.audit.record("tool_result", line);
        if tool.name == THINKS {
            let mut told = lock(&self.told);
            let (now, level) = thinks_harder(done, &self.limits.raised, told.thinking.as_ref());
            if let Some(level) = level {
                let line = json!({"effort": level.effort, "tokens": level.tokens});
                self.audit.record("thinking_raised", line);
                told.thinking = Some(level);
            }
            return now;
        }
        if let Some((path, caption)) = done.picture.as_ref().filter(|_| done.is_ok) {
            let line = lock(&self.told).shown.line(&tool.name, path, caption);
            if let Some(line) = line {
                self.inbox.say(&line);
            }
            done.note =
                "Capture ready for the chat relay. Attachment and viewing are unconfirmed.".into();
        }
        done
    }

    /// Runs a look-up that was decided, on whatever thread, and says what it brought.
    fn look_up(&self, call: Beside) {
        let Beside {
            id,
            name,
            given,
            decided,
        } = call;
        let (tool, done) = match decided {
            Decided::Not(tool, done) => (tool, *done),
            Decided::Runs(ready) => {
                let tool = self.tool(ready.tool);
                let asked = ready.asked(tool);
                let done = if ready.desk.stop.is_set() {
                    self.not_begun(tool, &ready.digest)
                } else {
                    match self.looked_up(&asked) {
                        Ok(done) => self.ran(tool, &ready.digest, done),
                        Err(no) => self.failed(no, &asked, &ready.digest),
                    }
                };
                (Some(ready.tool), done)
            }
        };
        self.answer(&id, &name, &given, tool.map(|at| self.tool(at)), &done);
    }

    /// A call that was let through and withdrawn before its turn came.
    fn not_begun(&self, tool: &Operation, digest: &str) -> Done {
        let line = json!({"op": tool.name, "action": digest, "ok": false});
        self.audit.record("tool_result", line);
        cancelled()
    }

    /// Says what a call brought, with a tool's first note once a request.
    fn answer(&self, id: &str, name: &str, given: &Args, tool: Option<&Operation>, done: &Done) {
        let mut told = lock(&self.told);
        let mut notes: Vec<&str> = vec![&done.note];
        if let Some(tool) = tool.filter(|tool| done.is_ok && !tool.first_note.is_empty())
            && told.introduced.insert(tool.name.clone())
        {
            notes.push(&tool.first_note);
        }
        notes.retain(|note| !note.is_empty());
        let changes = tool.is_some_and(|tool| tool.side_effect);
        let pictures: Vec<_> = done.looks.iter().map(|(_, address)| address).collect();
        let own = done.origin == jarvis_agent::tool::OWN;
        let mut result = json!({
            "id": id,
            "ok": done.is_ok,
            "text": done.text,
            "origin": if own { "own" } else { &done.origin },
            "note": notes.join("\n"),
            "acted": done.has_acted || (done.is_ok && changes),
            "uncertain": done.is_uncertain,
            "truncated": done.is_truncated,
            "pictures": pictures,
        });
        if !done.category.is_empty() && !done.is_ok {
            result["reason"] = (*done.category).into();
        }
        if !done.effort.is_empty() {
            result["effort"] = (*done.effort).into();
        }
        if !done.is_ok && matches!(&*done.category, "incomplete" | "stale") {
            // It never ran, and may be made as it is once the file was read.
            result["retry"] = true.into();
        }
        if done.category == "cancelled" && done.text == STOPPED {
            result["started"] = false.into();
        }
        if let Some(is_password) = jarvis_secrets::typed::is_password(name, given) {
            result["typed"] = if is_password { "password" } else { "words" }.into();
        }
        // The server keeps the state that it is told last.
        result["web_state"] = state::kept(&self.links.record(), self.links.unsaid_given()).into();
        self.inbox.ended(id);
        self.inbox.say(&json!({"result": result}));
        drop(told);
    }
}

impl Ready {
    fn asked<'a>(&'a self, tool: &'a Operation) -> Asked<'a> {
        Asked {
            tool,
            args: &self.args,
            moment: &self.moment,
            desk: &self.desk,
        }
    }
}

impl Work {
    pub fn new(
        first: First,
        profile: Profile,
        inbox: Arc<Inbox>,
        ground: Ground,
    ) -> Result<Self, String> {
        let failed = |error: &dyn std::fmt::Display| error.to_string();
        let here = jarvis_toolbox::Place::here("/proc/self/exe", None);
        let toolbox = Toolbox::new(here, ground.wire).map_err(|error| failed(&error))?;
        let (asks, watches) = (inbox.clone(), inbox.clone());
        let web = OfWeb {
            record: state::record(&first.web_state),
            leaves: Arc::new(move |addresses| asks.leaves(addresses)),
            reader: ground.reader,
            packages: ground.packages,
        };
        let (values, place) = (&profile.values, &profile.place);
        let relay = Arc::new(move |call, stop: &Stop| watches.watch(call, stop));
        let (groups, links) = groups::of_web(values, place, web, relay);
        let window = jarvis_services::Strata::read(values, jarvis_services::Mode::Normal);
        let window = window
            .ok_or("the settings of [strata] cannot be used")?
            .context;
        let empty = Map::new();
        let limits = Limits::of(values["chat"].as_object().unwrap_or(&empty), window);
        let boundary = settings::files(values, place);
        let boundary = boundary.ok_or("the settings of [files] cannot be used")?;
        let edits = Edits::new(profile.root().into(), boundary);
        let state = Path::new(&place.state);
        let tags = json!({"via": "web", "session": "web"});
        let audit = Audit {
            state: state.into(),
            rules: rules(&values["privacy"]),
            tags: tags.as_object().cloned().unwrap_or_default(),
            request: first.run_id.clone(),
            hears: None,
        };
        let told = Told {
            introduced: HashSet::new(),
            thinking: limits.thinking.clone(),
            shown: Shown::new(groups::pictures(place)),
            failed: HashMap::new(),
        };
        let went_on = first.chat_went_on != Some(false);
        links.made(&first.site_link);
        let request = Request {
            words: vec![first.words],
            keeps: usize::MAX,
            ..Request::default()
        };
        let host = Host {
            version: first.version,
            session: first.session,
            toolbox: Arc::new(toolbox),
            offered: profile.tools.iter().map(|tool| tool.name.clone()).collect(),
            groups,
            links,
            limits,
            audit,
            salt: bytes::random::<32>()
                .map_err(|error| failed(&error))?
                .to_vec(),
            once: Arc::default(),
            inbox,
            told: Mutex::new(told),
            profile,
        };
        let work = Self {
            host: Arc::new(host),
            record: Record::new(edits, first.began),
            sites: Sites::new(first.sites, first.chat_site, went_on),
            request,
            marks: json!({}),
            messages: 0,
            has_acted: false,
            showing: None,
            under_way: Vec::new(),
            decided: Vec::new(),
        };
        work.heard();
        Ok(work)
    }

    /// Tells the groups the user's own words.
    fn heard(&self) {
        let words = self.request.words.last().map(String::as_str);
        let groups = self.host.groups.iter();
        groups.for_each(|group| group.heard(words.unwrap_or_default()));
    }

    /// Does what comes until nothing does any more.
    pub fn go_on(&mut self, lines: &Receiver<Value>) {
        while let Ok(mut line) = lines.recv() {
            if line["call"].is_object() {
                let call = line["call"].take();
                self.call(&call);
                continue;
            }
            self.settle();
            if let Some(words) = line["words"].as_str() {
                self.request.added(words.into());
                self.record.words_added();
                lock(&self.host.told).failed.clear();
                self.heard();
            } else if line["fetched"].is_object() {
                let fetched = &line["fetched"];
                self.record
                    .fetched(text(fetched, "path"), text(fetched, "how"));
            } else if line.get("finish").is_some() {
                let finished = self.finish(&line);
                self.host.inbox.say(&json!({"finished": finished}));
            }
        }
        self.begin();
        self.settle();
    }

    // --- calls ----------------------------------------------------------------------------------

    /// Waits for the look-ups under way. A fault in one of them, which is no tool's failure, ends the
    /// request.
    fn settle(&mut self) {
        for look_up in std::mem::take(&mut self.under_way) {
            if look_up.join().is_err() {
                self.host.inbox.end();
            }
        }
    }

    /// Begins the look-ups that were decided, side by side.
    fn begin(&mut self) {
        for call in std::mem::take(&mut self.decided) {
            if self.under_way.len() >= BESIDE {
                self.settle();
            }
            let host = self.host.clone();
            self.under_way
                .push(thread::spawn(move || host.look_up(call)));
        }
    }

    /// Runs a call after those before it, or begins a look-up beside its neighbours.
    fn call(&mut self, call: &Value) {
        let (id, given) = (text(call, "id").to_owned(), text(call, "name").to_owned());
        let name = known_as(&given).to_owned();
        let runs_beside = self.host.runs_beside(&name);
        let heard: Vec<_> = call["heard"].as_array().cloned().unwrap_or_default();
        let marks = &call["marks"];
        if !runs_beside {
            self.begin();
        }
        // A look-up under way may be reading them.
        if !runs_beside || !heard.is_empty() || *marks != self.marks {
            self.settle();
        }
        for row in &heard {
            let heard = again(row);
            if GIVES_ADDRESSES.contains(&&*heard.origin) {
                self.host.links.gave(&heard.text);
            }
            self.request.saw(heard, HashSet::new());
        }
        if *marks != self.marks {
            self.marked(marks);
            self.marks = marks.clone();
        }
        let left = call["seconds"]
            .as_f64()
            .and_then(|it| Duration::try_from_secs_f64(it).ok());
        let until = Instant::now() + left.unwrap_or(NO_LIMIT).min(NO_LIMIT);
        let decided = self.decide(&id, &name, &call["args"], text(call, "read"), until);
        let given_args = call["args"].as_object().cloned().unwrap_or_default();
        if !runs_beside {
            let (tool, done) = self.act(decided);
            let tool = tool.map(|at| self.host.tool(at));
            self.host.answer(&id, &given, &given_args, tool, &done);
            return;
        }
        self.decided.push(Beside {
            id,
            name: given,
            given: given_args,
            decided,
        });
        if call["following"].as_u64().unwrap_or_default() == 0 {
            self.begin();
        }
    }

    /// Notes what the server knows of outside text in the request, also of its earlier turns.
    fn marked(&mut self, marks: &Value) {
        let names = |name: &str| {
            let names = marks[name].as_array().into_iter().flatten();
            names.filter_map(Value::as_str).map(str::to_owned)
        };
        self.request.outside.extend(names("outside"));
        if self.request.first_outside.is_none() {
            self.request.first_outside = names("first").next();
        }
        self.request.lost.extend(names("lost"));
    }

    /// Decides one call and logs it. What goes wrong is a result, too. `read` is the revision at which the
    /// engine read all of the file that the call changes.
    fn decide(
        &mut self,
        id: &str,
        name: &str,
        args: &Value,
        read: &str,
        until: Instant,
    ) -> Decided {
        let host = self.host.clone();
        let tools = &host.profile.tools;
        let runs_there = ENGINES.contains(&name) || name == DOWNLOADS;
        let at = tools.iter().position(|tool| tool.name == name);
        let at = at.filter(|_| !runs_there);
        let stop = host.inbox.stop_of(id);
        if stop.is_set() {
            return Decided::Not(at, cancelled().into());
        }
        let Some(at) = at else {
            let name: String = name.chars().take(NAMED).collect();
            let line = json!({"op": name, "reason": "not offered"});
            host.audit.record("tool_denied", line);
            return Decided::Not(None, Done::not(UNKNOWN, "").into());
        };
        let tool = &tools[at];
        let args = match tool.check(args) {
            Ok(args) => args,
            Err(why) => {
                let line = json!({"op": name, "reason": why});
                host.audit.record("tool_rejected", line);
                return Decided::Not(
                    Some(at),
                    Done::not(format!("Not run: {why}"), "invalid").into(),
                );
            }
        };
        self.messages += 1;
        let moment = Moment {
            request: Arc::new(self.request.clone()),
            is_contained: false,
            heard: "".into(),
            message: self.messages,
            beside: 1,
            has_acted: self.has_acted,
            until,
            given: Arc::new(Given::default()),
            once: host.once.clone(),
        };
        // An action is waited for, so that what it did is known.
        let stop = if tool.side_effect {
            stop
        } else {
            stop.by(until)
        };
        let mut ready = Box::new(Ready {
            tool: at,
            digest: digest(name, &args, &host.salt),
            args,
            moment,
            desk: host.desk(stop),
        });
        let asked = ready.asked(tool);
        let nothing = Nothing;
        let group = host.group(name).unwrap_or(&nothing);
        if let Some((done, event, line)) = steered(&asked, group, host.profile.root()) {
            host.audit.record(&event, line);
            return Decided::Not(Some(at), done.into());
        }
        if !read.is_empty() {
            let path = asked.args.get("path").and_then(Value::as_str);
            self.record
                .edits
                .read_by_engine(path.unwrap_or_default(), read);
        }
        let bound = match caught(|| group.prepare(&asked)) {
            Ok(bound) => bound,
            Err(failed) => {
                let done = host.failed(failed.into(), &asked, &ready.digest);
                return Decided::Not(Some(at), done.into());
            }
        };
        ready.args = bound;
        ready.digest = digest(name, &ready.args, &host.salt);
        let line = json!({
            "op": name,
            "args": logged(tool, group, &ready.args, Vec::new()),
            "action": ready.digest,
        });
        host.audit.record("tool_call", line);
        if tool.side_effect {
            self.request.ran(name, ready.args.clone());
        }
        Decided::Runs(ready)
    }

    /// Runs a call that has its turn alone. The record of the request's work judges it once more.
    fn act(&mut self, decided: Decided) -> (Option<usize>, Done) {
        let ready = match decided {
            Decided::Not(tool, done) => return (tool, *done),
            Decided::Runs(ready) => ready,
        };
        let host = self.host.clone();
        let tool = host.tool(ready.tool);
        let asked = ready.asked(tool);
        if ready.desk.stop.is_set() {
            return (Some(ready.tool), host.not_begun(tool, &ready.digest));
        }
        self.has_acted |= tool.side_effect;
        // A fault here ends its call alone.
        let done = catch_unwind(AssertUnwindSafe(|| self.done(&host, &asked)));
        let done = done.unwrap_or_else(|_| Err(No::new(Why::Broken, "PanicException", "")));
        let done = match done {
            Ok((done, check)) => {
                let done = host.ran(tool, &ready.digest, done);
                self.read(&host, &asked, &done, check);
                done
            }
            Err(no) => host.failed(no, &asked, &ready.digest),
        };
        (Some(ready.tool), done)
    }

    fn done(&mut self, host: &Host, asked: &Asked<'_>) -> Result<(Done, Option<u64>), No> {
        let (tool, args) = (asked.tool, asked.args);
        let inbox = host.inbox.clone();
        let mut ask = || inbox.scope();
        if tool.name == SITES {
            let request = &self.request;
            let done = self.sites.run(&mut self.record, args, request, &mut ask)?;
            return Ok((done, None));
        }
        self.showing = match args.get("path").and_then(Value::as_str) {
            Some(path) if tool.name == LISTS => {
                self.record.edits.writable(path)?;
                // Of one that is not there the tool itself says so.
                self.record.edits.revision(path).ok()
            }
            _ => None,
        };
        let mut run = |args: &Args| {
            let asked = Asked { args, ..*asked };
            host.looked_up(&asked)
        };
        let call = Call {
            tool,
            args,
            request: &self.request,
        };
        let (mut done, check) = self.record.call(call, &mut ask, &mut run)?;
        if tool.name == STYLE && done.is_ok && args.contains_key("language") {
            done.text = "Saved speech settings. Written language follows the request.".into();
        }
        Ok((done, check))
    }

    /// Notes what the model reads of a result.
    fn read(&mut self, host: &Host, asked: &Asked<'_>, done: &Done, check: Option<u64>) {
        let most = host.limits.tool_text_chars;
        let read: String = done.text.chars().take(most).collect();
        let read = inert(&read);
        if let Some(check) = check {
            self.record.delivered(check, done, &read);
        }
        let shown = if is_trusted(&done.origin) {
            read
        } else {
            format!("<data origin=\"{}\">{read}</data>", done.origin)
        };
        let has_all = host
            .group(&asked.tool.name)
            .is_some_and(|group| group.delivered(asked, &shown));
        if asked.tool.name == LISTS
            && has_all
            && let Some(path) = asked.args.get("path").and_then(Value::as_str)
            && let Some(revision) = self.showing.take()
        {
            self.record.edits.was_shown(path, revision);
        }
    }

    // --- the end --------------------------------------------------------------------------------

    /// The reply as the sites leave it, with the change to one that it holds, and what the user is told of
    /// the work here.
    fn finish(&mut self, line: &Value) -> Value {
        let mut reply = text(line, "finish").to_owned();
        self.record.is_complete |= line["complete"] == true;
        self.record.finish();
        let mut finished = json!({
            "notes": self.record.notes(),
            "checked": self.record.has_checks(),
        });
        let inbox = self.host.inbox.clone();
        let has_sites = self.host.offered.iter().any(|name| name == SITES);
        if line["site"] == true && has_sites {
            // The words may ask for a site that nobody staged.
            let _ = self.record.scope(&mut || inbox.scope());
            let verify = &mut |reply: &str| inbox.verify(reply);
            let (said, change) = self.sites.deliver(&self.record, reply, verify);
            reply = said;
            if let Some(change) = change {
                finished["site_change"] = change;
            }
        }
        finished["reply"] = reply.into();
        finished
    }
}

impl Drop for Work {
    fn drop(&mut self) {
        // What still runs for the request, such as a browser, ends with it.
        let desk = self.host.desk(Stop::default());
        self.host.groups.iter().for_each(|group| group.left(&desk));
    }
}

/// In place of the group of a tool that this program does by itself.
struct Nothing;

impl Group for Nothing {
    fn has(&self, _: &str) -> bool {
        false
    }

    fn run(&self, _: &Asked<'_>) -> Result<Done, Failed> {
        Err(Failed::new(How::Broken, "nothing does it"))
    }
}

#[cfg(test)]
mod tests;
