//! What the engine works with here: the program on the other side, and the tools of this process.
use crate::{
    Place,
    link::Link,
    messages::{Message, Notes, Start, Texts},
    request,
};
use anyhow::Result;
use jarvis_engine::{
    Abilities, Call, Clock, Conversation, Host, Interaction, Model, ModelError, Original,
    SearchLimits, Settings, Steer, Store, Tools, Workspace, agent::named, tools,
};
use jarvis_local::{Local, Numbers};
use serde_json::{Map, Value, json};
use std::{
    any::Any,
    cell::RefCell,
    collections::{BTreeSet, HashSet, VecDeque},
    hash::{BuildHasher, RandomState},
    path::PathBuf,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

/// The other side may take this much longer than the time a model call has.
const SLACK: Duration = Duration::from_secs(5);
/// How long a tool on the other side has to say how it ended after a stop.
const SETTLE: Duration = Duration::from_secs(2);
/// Characters of a result from there that are kept. The model reads far fewer of them.
const MAX_TEXT: usize = 256 * 1024;

/// Why the other side could not get an answer from the model.
#[derive(Debug)]
pub struct Refused {
    pub code: String,
    pub text: String,
}
impl std::fmt::Display for Refused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.text)
    }
}
impl std::error::Error for Refused {}

pub struct Program {
    pub conv: Conversation,
    link: Arc<Link>,
    /// None where every tool runs on the other side.
    local: Option<Local>,
    here: BTreeSet<String>,
    offered: BTreeSet<String>,
    settings: Settings,
    /// Everything the user wrote in this request.
    owner: String,
    instructions: Texts,
    notes: Notes,
    timezone: jiff::tz::TimeZone,
    /// The other side decides on each edit and command here.
    checks: bool,
    /// Marks of the outside text the other side has been told.
    told: HashSet<u64>,
    marks: RandomState,
    /// The user said no to a command there, so no other one runs in this request.
    no_commands: bool,
    summarized: RefCell<String>,
    /// The user's words cut an answer that is being said.
    speaks: bool,
    /// Whom the instructions work for.
    person: String,
    /// The numbers given in the request, for sums where there is no folder.
    numbers: Numbers,
    /// Calls that began together, in the order their results are asked for.
    begun: VecDeque<Result<String, Value>>,
}

impl Program {
    pub fn new(
        mut start: Start,
        here: BTreeSet<String>,
        conv: Conversation,
        place: Option<&Place>,
        abilities: &Abilities,
        link: Arc<Link>,
    ) -> Result<Self> {
        let mut local = place
            .filter(|_| !here.is_empty())
            .map(|place| request::local(&start, place, abilities, &link.tasks))
            .transpose()?;
        let offered: BTreeSet<_> = start.tools.iter().map(|tool| tool.name.clone()).collect();
        let mut settings = std::mem::take(&mut start.limits).settings();
        settings.denied = tools::CATALOG["tools"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|tool| tool["schema"]["function"]["name"].as_str())
            .filter(|name| !offered.contains(*name))
            .map(str::to_owned)
            .collect();
        let timezone = match &start.timezone {
            Some(name) => jiff::tz::TimeZone::get(name)?,
            None => jiff::tz::TimeZone::system(),
        };
        if let Some(local) = &mut local {
            local.zone.clone_from(&timezone);
            local.set_budget(settings.result_chars);
            local.brings_notes();
        }
        Ok(Self {
            conv,
            link,
            local,
            here,
            offered,
            settings,
            owner: String::new(),
            instructions: start.instructions,
            notes: start.notes,
            timezone,
            checks: start.checks,
            told: HashSet::new(),
            marks: RandomState::new(),
            no_commands: false,
            summarized: RefCell::new(start.chat.tried),
            speaks: abilities.speaks,
            person: abilities.person.clone(),
            numbers: Numbers::default(),
            begun: VecDeque::new(),
        })
    }

    /// Have the other side run a tool. Without an answer nobody knows what became of it.
    fn numbers(&mut self) -> &mut Numbers {
        match &mut self.local {
            Some(local) => local.numbers(),
            None => &mut self.numbers,
        }
    }
    /// The model reads this result next, and may work with its numbers.
    fn read(&mut self, result: &Value) {
        if result["ok"] == true {
            let text = result["text"].as_str().unwrap_or_default().to_owned();
            self.numbers().stage(&text);
        }
    }
    fn there(&self, call: &Call<'_>) -> Value {
        self.send(call).unwrap_or_else(|refused| refused)
    }
    /// The same. An error is the result of a call that the other side never got.
    fn send(&self, call: &Call<'_>) -> Result<Value, Value> {
        let ask = self.question(self.link.call().as_deref(), call, 0)?;
        self.pose(ask).map(|id| self.answer(&id))
    }
    /// The question that the model's call `id` is, or why it is not asked. `following` is how many more calls the
    /// other side gets before it may begin with any of them.
    fn question(
        &self,
        id: Option<&str>,
        call: &Call<'_>,
        following: usize,
    ) -> Result<Value, Value> {
        if self.link.cancel.load(Ordering::Acquire) {
            return Err(stopped());
        }
        let ask = json!({"call":id,"approved":self.link.approved(),"name":call.name,"args":call.args,
            "outside":call.outside,"reviewed":call.reviewed,"automatic":call.automatic,"following":following});
        if !Link::fits("tool_call", &ask) {
            return Err(json!({"ok":false,"started":false,"reason":"too_large",
                "text":"Not done: this call is too long."}));
        }
        Ok(ask)
    }
    /// Only begin it.
    fn pose(&self, ask: Value) -> Result<String, Value> {
        self.link.pose("tool_call", ask).ok_or_else(stopped)
    }
    fn answer(&self, id: &str) -> Value {
        let answer = self.link.answer(id, None, SETTLE, false, |message| {
            let Message::ToolResult { result, .. } = message else {
                return None;
            };
            Some(result)
        });
        answer.map_or_else(
            || {
                json!({"ok":false,"started":true,"uncertain":true,"reason":"cancelled",
                    "text":"Stopped. Its result is unknown."})
            },
            received,
        )
    }
    /// The pieces of text from outside that the other side was not told yet. An empty one only says
    /// that some was lost.
    fn untold(&self, outside: &[String]) -> (HashSet<u64>, Vec<String>) {
        let mut new = HashSet::new();
        let mut pieces = vec![];
        for text in outside.iter().filter(|text| !text.is_empty()) {
            let mark = self.marks.hash_one(text);
            if !self.told.contains(&mark) && new.insert(mark) {
                pieces.push(text.clone());
            }
        }
        (new, pieces)
    }
}

#[cfg(target_os = "linux")]
type Reach = jarvis_local::confined::Reach;
/// Only a command in a sandbox can be kept to a folder.
#[cfg(not(target_os = "linux"))]
type Reach = ();

impl Program {
    /// Logs how a call ended, or a rule the engine applied. A name that no tool has is the model's
    /// own word and stays out.
    fn log(&self, receipt: &Value) {
        let what = receipt["event"].as_str();
        if let Some(what) = what.filter(|what| *what != "tool_outcome") {
            return self.link.log.step(what);
        }
        let name = receipt["op"].as_str().unwrap_or_default();
        let known = self.offered.contains(name) || jarvis_engine::tools::lookup(name).is_some();
        let name = if known { name } else { "unknown" };
        self.link.log.tool(name, receipt, self.link.cut_off());
    }
}

fn stopped() -> Value {
    json!({"ok":false,"started":false,"reason":"cancelled","text":"Stopped before it began."})
}

/// Whether the other side lets this edit or command begin here. An error is its result instead.
fn checked(link: &Link, name: &str, args: &Value) -> Result<Reach, Value> {
    let ask = json!({"name":name,"args":args});
    if !Link::fits("check", &ask) {
        return Err(json!({"ok":false,"started":false,"reason":"too_large",
            "text":"Not done: this call is too long."}));
    }
    let answer = link.ask("check", ask, None, Duration::ZERO, false, |message| {
        let Message::Checked {
            ok,
            text,
            reason,
            read_only,
            folder,
            ..
        } = message
        else {
            return None;
        };
        Some(if !ok {
            let reason = if reason.is_empty() {
                "edit_scope"
            } else {
                &reason
            };
            Err(json!({"ok":false,"started":false,"reason":reason,"text":text}))
        } else {
            reach(read_only, folder, text)
        })
    });
    answer.unwrap_or_else(|| {
        Err(json!({"ok":false,"started":false,"reason":"cancelled",
            "text":"Stopped before it began."}))
    })
}
#[cfg(target_os = "linux")]
fn reach(read_only: bool, folder: Option<String>, note: String) -> Result<Reach, Value> {
    Ok(Reach {
        read_only,
        folder: folder.map(Into::into),
        note,
    })
}
#[cfg(not(target_os = "linux"))]
fn reach(read_only: bool, folder: Option<String>, _note: String) -> Result<Reach, Value> {
    if read_only || folder.is_some() {
        return Err(json!({"ok":false,"started":false,"reason":"edit_scope",
            "text":"Commands cannot be limited on this computer."}));
    }
    Ok(())
}

/// A result from the other side, without what the engine believes only of its own tools.
pub fn received(mut result: Map<String, Value>) -> Value {
    result.retain(|key, value| {
        !value.is_null()
            && !["tool_outcome", "model_text", "own_words", "images"].contains(&key.as_str())
    });
    if result.get("ok") == Some(&json!(false)) && !result.contains_key("text") {
        let reason = result.get("reason").and_then(Value::as_str);
        let text = format!("Action refused: {}", reason.unwrap_or("failed"));
        result.insert("text".into(), json!(text));
    }
    // The model sees them as it sees what a preview shows.
    if let Some(pictures) = result.remove("pictures") {
        let shown = pictures.as_array().into_iter().flatten().filter(|picture| {
            let picture = picture.as_str().unwrap_or_default();
            ["png", "jpeg", "webp", "gif"]
                .iter()
                .any(|kind| picture.starts_with(&format!("data:image/{kind};base64,")))
        });
        result.insert("images".into(), shown.cloned().collect());
    }
    if let Some(Value::String(text)) = result.get_mut("text")
        && let Some((end, _)) = text.char_indices().nth(MAX_TEXT)
    {
        text.truncate(end);
    }
    if !result.get("ok").is_some_and(Value::is_boolean)
        || !result.get("text").is_some_and(Value::is_string)
    {
        return json!({"ok":false,"started":true,"uncertain":true,"reason":"invalid_result",
            "text":"The result could not be read."});
    }
    Value::Object(result)
}

impl Host for Program {
    fn settings(&self) -> Settings {
        self.settings.clone()
    }
    fn active(&self) -> bool {
        self.link.active()
    }
}

impl Model for Program {
    fn complete(
        &self,
        body: Value,
        _cancel: &AtomicBool,
        delta: &mut dyn FnMut(Value),
        timeout: Duration,
    ) -> Result<Value, ModelError> {
        // Not a summary or a check the engine makes for itself.
        let yields = self.speaks && body["stream"] == true;
        let ask = json!({"body":body,"timeout_ms":timeout.as_millis() as u64});
        if !Link::fits("model_call", &ask) {
            return Err(lost("too_large", "The request is too long for the model."));
        }
        let (began, mut first) = (Instant::now(), None);
        let answer = self.link.ask(
            "model_call",
            ask,
            Some(timeout + SLACK),
            Duration::ZERO,
            yields,
            |message| match message {
                Message::ModelDelta { delta: part, .. } => {
                    first.get_or_insert_with(Instant::now);
                    delta(part);
                    None
                }
                Message::ModelResult { response, .. } => {
                    Some(if response["choices"][0]["message"].is_object() {
                        Ok(response)
                    } else {
                        Err(lost(
                            "invalid_response",
                            "The model's reply could not be read.",
                        ))
                    })
                }
                Message::ModelError {
                    text,
                    code,
                    passing,
                    busy,
                    ..
                } => Some(Err(ModelError {
                    passing: passing.then_some(if busy {
                        "the model is busy"
                    } else {
                        "the connection was lost"
                    }),
                    busy,
                    steered: false,
                    error: Refused { code, text }.into(),
                })),
                _ => None,
            },
        );
        let answer = answer.unwrap_or_else(|| {
            let mut error = lost("no_answer", "The model did not answer in time.");
            error.steered = yields && self.link.steering();
            Err(error)
        });
        // Withdrawn for what the user added, which is no fault.
        let steered = answer.as_ref().is_err_and(|error| error.steered);
        let cut_off = self.link.cut_off();
        let cut_off = cut_off.or(steered.then_some(jarvis_log::Outcome::Stopped));
        self.link.log.model(began, first, cut_off, &answer);
        answer
    }
}
fn lost(code: &str, text: &str) -> ModelError {
    let (code, text) = (code.to_owned(), text.to_owned());
    ModelError {
        passing: None,
        busy: false,
        steered: false,
        error: Refused { code, text }.into(),
    }
}

impl Tools for Program {
    /// The other side offers only what it can run.
    fn available(&self, name: &str) -> bool {
        self.offered.contains(name)
    }
    fn execute(
        &mut self,
        call: Call<'_>,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Result<Value> {
        if call.name == "calculate" && self.local.is_none() && self.here.contains(call.name) {
            return Ok(self.numbers.answer(call.args));
        }
        let local = self
            .local
            .as_mut()
            .filter(|_| self.here.contains(call.name));
        let Some(local) = local else {
            let command = call.name == "run_command";
            if command && self.no_commands {
                return Ok(
                    json!({"ok":false,"started":false,"reason":"command_stopped",
                    "text":"Commands are blocked for this request."}),
                );
            }
            if call.early
                && let Some(begun) = self.begun.pop_front()
            {
                let result = begun.map_or_else(|refused| refused, |id| self.answer(&id));
                self.read(&result);
                return Ok(result);
            }
            let (new, outside) = self.untold(call.outside);
            let sent = self.send(&Call {
                outside: &outside,
                ..call
            });
            if sent.is_ok() {
                self.told.extend(new);
            }
            let result = sent.unwrap_or_else(|refused| refused);
            self.no_commands |= command && result["reason"] == "denied";
            self.read(&result);
            return Ok(result);
        };
        let (name, args, outside) = (call.name, call.args, call.outside);
        let link = &self.link;
        if self.checks && matches!(name, "write_file" | "run_command") {
            match checked(link, name, args) {
                Ok(reach) => {
                    #[cfg(target_os = "linux")]
                    {
                        if local.confinement.is_none() && !reach.everything() {
                            return Ok(json!({"ok":false,"started":false,"reason":"edit_scope",
                                "text":"Commands cannot be limited here."}));
                        }
                        local.reach = reach;
                    }
                    #[cfg(not(target_os = "linux"))]
                    let () = reach;
                }
                Err(refused) => return Ok(refused),
            }
        }
        // A yes counts only while the request may still go on.
        let approve = &mut |request| {
            let answer = approve(request);
            if link.active() && !cancel.load(Ordering::Acquire) {
                answer
            } else {
                "deny".into()
            }
        };
        let result = if call.reviewed {
            local.execute_reviewed(name, args, outside, cancel, approve)
        } else {
            local.execute(name, args, outside, cancel, approve)
        };
        // What was approved for it says nothing about a call there.
        self.link.approved();
        // The tools here keep their own record. The other side gets the same one.
        let record = &result["tool_outcome"];
        if record["started"] == true {
            self.log(record);
            self.link.record(record);
        } else {
            self.audit(record)?;
        }
        Ok(result)
    }
    fn begins(&mut self, call: &str) {
        let call = Some(call).filter(|call| !call.is_empty());
        self.link.running(call.map(str::to_owned));
    }
    fn ahead(&mut self, calls: &[(&str, Call<'_>)]) {
        self.begun.clear();
        let mut asks = vec![];
        for (id, call) in calls {
            let (new, outside) = self.untold(call.outside);
            let call = Call {
                outside: &outside,
                ..*call
            };
            let ask = self.question(Some(id), &call, calls.len());
            if ask.is_ok() {
                self.told.extend(new);
            }
            asks.push(ask);
        }
        // Only those that are sent, or the other side would wait for one that never comes.
        let mut following = asks.iter().filter(|ask| ask.is_ok()).count();
        for ask in asks {
            let posed = ask.and_then(|mut ask| {
                following -= 1;
                ask["following"] = json!(following);
                self.pose(ask)
            });
            self.begun.push_back(posed);
        }
    }
    fn whole_part(&self, name: &str, arguments: &str) -> Option<Value> {
        let ask = json!({"name":name,"arguments":arguments});
        if !Link::fits("cut_call", &ask) {
            return None;
        }
        self.link
            .ask("cut_call", ask, None, Duration::ZERO, false, |message| {
                let Message::CutArgs { args, .. } = message else {
                    return None;
                };
                Some(args.map(Value::Object))
            })
            .flatten()
    }
    fn built(&mut self, output: &str) {
        self.link
            .tell("event", json!({"event":{"type":"built","path":output}}));
    }
    fn read_page(
        &mut self,
        args: &Value,
        _cancel: &AtomicBool,
        searches: &mut SearchLimits,
    ) -> Value {
        let result = self.there(&Call {
            name: "web_read",
            args,
            outside: &[],
            reviewed: false,
            automatic: false,
            early: false,
        });
        for _ in 0..result["searches"].as_u64().unwrap_or(0).min(3) {
            searches.record("web_search", result["ok"] == true);
        }
        self.read(&result);
        result
    }
    fn read_results(
        &self,
        found: &str,
        query: &str,
        count: usize,
        _cancel: &AtomicBool,
    ) -> Vec<(String, String)> {
        let ask = json!({"found":found,"query":query,"count":count});
        let pages = self.link.ask(
            "read_results",
            ask,
            None,
            Duration::ZERO,
            false,
            |message| {
                let Message::Pages { pages, .. } = message else {
                    return None;
                };
                Some(pages)
            },
        );
        let pages = pages.unwrap_or_default().into_iter().take(count);
        pages.map(|page| (page.url, page.text)).collect()
    }
}

/// What a result begins with when its call did not work.
const FAILED: [&str; 5] = jarvis_contracts::Json::new(jarvis_contracts::REPLIES)
    .at("failed_call")
    .list();
/// What the chat so far says that the model did not make up, the newest first. A failed call can
/// repeat the model's own words, and a sum always does before its answer.
fn given_before(messages: &[Value]) -> Vec<&str> {
    let failed = |text: &str| {
        // Text from outside is kept in its wrapper.
        let said = text.strip_prefix("<data origin=");
        let said = said.and_then(|rest| rest.split_once('>'));
        let said = said.map_or(text, |(_, said)| said);
        let after = |word: &str| {
            said.strip_prefix(word)
                .is_some_and(|rest| rest.starts_with(':'))
        };
        FAILED.iter().any(|word| after(word))
    };
    let mut given = vec![];
    // The sums among the calls that the results after them belong to.
    let mut sums = HashSet::new();
    for message in messages {
        if let Some(calls) = message["tool_calls"].as_array() {
            let named = calls
                .iter()
                .filter(|call| call["function"]["name"] == "calculate");
            sums = named.filter_map(|call| call["id"].as_str()).collect();
        }
        let Some(text) = message["content"].as_str() else {
            continue;
        };
        if message["role"] != "tool" {
            given.push(text);
        } else if !failed(text) {
            let sum = message["tool_call_id"].as_str();
            let sum = sum.is_some_and(|id| sums.contains(id));
            let answer = text.rsplit(" = ").next().filter(|_| sum);
            given.push(answer.unwrap_or(text));
        }
    }
    given.reverse();
    given
}

impl Workspace for Program {
    fn notices(&mut self) -> Vec<String> {
        self.link.tasks.notices()
    }
    fn access(&self) -> bool {
        self.local.is_some()
            || jarvis_local::TOOLS
                .iter()
                .any(|name| self.offers_files(name))
    }
    fn allowed(&self) -> bool {
        self.local.as_ref().is_none_or(Local::allowed)
    }
    fn set_mode(&mut self, mode: &str) {
        if let Some(local) = &mut self.local {
            local.set_mode(mode);
        }
    }
    fn begin_turn(&mut self) {
        self.owner.clear();
        self.told.clear();
        self.no_commands = false;
        self.numbers = Numbers::default();
        if let Some(local) = &mut self.local {
            local.begin_turn();
        }
        // What was said before is known to the model as well.
        let messages = self.conv.messages(usize::MAX);
        let numbers = self.numbers();
        for words in given_before(&messages) {
            numbers.earlier(words);
        }
    }
    fn user_words(&mut self, words: &str) {
        self.owner.push('\n');
        self.owner.push_str(words);
        self.numbers.add(words);
        if let Some(local) = &mut self.local {
            local.user_words(words);
        }
    }
    fn also_read(&mut self, text: &str) {
        self.numbers().stage(text);
    }
    fn begin_message(&mut self) {
        self.numbers.next_message();
        if let Some(local) = &mut self.local {
            local.begin_message();
        }
    }
    fn set_timeout(&mut self, command: Duration, longest: Duration) {
        if let Some(local) = &mut self.local {
            local.set_timeout(command, longest);
        }
    }
    fn revisit_inspections(&mut self) {
        if let Some(local) = &mut self.local {
            local.revisit_inspections();
        }
    }
    fn refusals(&self) -> Value {
        json!({"here":self.local.as_ref().map(Local::refusals),"no_commands":self.no_commands})
    }
    fn restore_refusals(&mut self, saved: &Value) {
        self.no_commands |= saved["no_commands"] == true;
        if let Some(local) = &mut self.local {
            local.restore_refusals(&saved["here"]);
        }
    }
    fn go_on(&mut self, recovering: bool) {
        if let Some(local) = &mut self.local {
            local.go_on(recovering);
        }
    }
    fn finish_turn(&mut self, interrupted: bool) -> Result<()> {
        self.local.as_mut().map_or(Ok(()), |local| {
            local.finish_turn(interrupted).map_err(anyhow::Error::msg)
        })
    }
    fn edit_denied(&self) -> bool {
        self.local.as_ref().is_some_and(Local::edit_denied)
    }
    fn commands_blocked(&self) -> bool {
        self.no_commands || self.local.as_ref().is_some_and(Local::commands_blocked)
    }
    fn unrestricted(&self, _name: &str) -> bool {
        false
    }
    /// Never a change of a file: after a restart the model may ask for the one it made once more.
    fn repeats(&self, name: &str) -> bool {
        let looks = || tools::lookup(name).is_some_and(|tool| tool["effect"] != true);
        let kept = matches!(name, "todo_write" | "read_guide" | "use_tools");
        self.checks && (name == "run_command" || !kept && looks())
    }
    fn automatic_file_command(&self, args: &Value) -> bool {
        self.local
            .as_ref()
            .is_some_and(|local| local.automatic_file_command(args))
    }
    fn named_outside(&self, value: &str, outside: &[String]) -> bool {
        jarvis_local::from_outside(value, &self.owner, outside)
    }
    fn said(&self, args: &Value, before: &[Value]) -> bool {
        jarvis_local::repeats(args, before, &self.owner)
            || jarvis_local::owns_effect(args, &self.owner)
    }
    fn mostly_said(&self, text: &str) -> bool {
        jarvis_local::owned(text, &self.owner, false)
    }
    fn document_allowed(&self, args: &Value, outside: &[String]) -> bool {
        fn named(value: &Value, check: &dyn Fn(&str) -> bool) -> bool {
            match value {
                Value::String(text) => check(text),
                Value::Array(rows) => rows.iter().any(|row| named(row, check)),
                Value::Object(map) => map.values().any(|field| named(field, check)),
                _ => false,
            }
        }
        match &self.local {
            Some(local) => local.document_allowed(args, outside),
            None => !named(args, &|text| self.named_outside(text, outside)),
        }
    }
    fn starts_project(&self, path: &str) -> bool {
        self.local
            .as_ref()
            .is_some_and(|local| local.starts_project(path))
    }
    fn revision_key(&self, path: &str) -> Option<String> {
        match &self.local {
            Some(local) => local.revision_key(path),
            None => Some(path.to_owned()),
        }
    }
    fn reads_anew(&mut self, path: &str) -> bool {
        self.local
            .as_mut()
            .is_some_and(|local| local.reads_anew(path))
    }
    fn shown_args(&self, args: &Value) -> Value {
        self.local
            .as_ref()
            .map_or_else(|| args.clone(), |local| local.shown_args(args))
    }
    fn recovery(&self) -> Value {
        self.local.as_ref().map_or(Value::Null, Local::recovery)
    }
    fn interrupted_changes(&self) -> String {
        self.local
            .as_ref()
            .map_or_else(String::new, Local::interrupted_changes)
    }
    fn opening(&self) -> Option<String> {
        let text = &self.instructions.system;
        (!text.is_empty()).then(|| text.clone())
    }
    /// Only what the other side sent. Nothing in the folder counts as an instruction.
    fn preferences(&self) -> Value {
        let inert = |text: &str| text.trim().replace('<', "&lt;").replace('>', "&gt;");
        json!({"user":inert(&self.instructions.user),"project":inert(&self.instructions.project)})
    }
    fn saved_notes(&self) -> String {
        jarvis_local::note_block("everywhere", &self.notes.everywhere)
            + &jarvis_local::note_block("this project", &self.notes.project)
    }
    fn remember(&mut self, args: &Value, seen: &[String]) -> Value {
        let note = args["note"].as_str().unwrap_or_default();
        if args["action"] != "forget"
            && let Some(mut refused) = jarvis_local::outside_note(note, &self.owner, seen)
        {
            let text = refused["text"].as_str().unwrap_or_default();
            refused["text"] = json!(named(text, &self.person));
            return refused;
        }
        self.there(&Call {
            name: "remember",
            args,
            outside: seen,
            reviewed: false,
            automatic: false,
            early: false,
        })
    }
    fn has_scratch(&self) -> bool {
        self.local
            .as_ref()
            .is_some_and(|local| local.scratch_dir().is_some())
    }
    fn stage_attachment(&self, original: &Original) -> Option<String> {
        self.local
            .as_ref()?
            .stage_attachment(original.extension, &original.bytes)
    }
    fn persist_output(&self, call: &str, text: &str) -> Option<PathBuf> {
        self.local.as_ref()?.persist_tool_output(call, text)
    }
}
impl Program {
    /// The history that could not be summarized, by its hash, or "". The next request brings it.
    pub fn tried(&self) -> String {
        self.summarized.borrow().clone()
    }

    fn offers_files(&self, name: &str) -> bool {
        name != "calculate" && self.offered.contains(name)
    }
}

/// The other side keeps the chat. It gets every change with `finish`.
impl Store for Program {
    fn conversation(&self) -> &Conversation {
        &self.conv
    }
    fn conversation_mut(&mut self) -> &mut Conversation {
        &mut self.conv
    }
    fn retained(&self) -> bool {
        true
    }
    fn verify_revision(&self) -> Result<()> {
        Ok(())
    }
    fn save(&mut self) -> Result<()> {
        Ok(())
    }
    fn save_turn(&mut self, _media: &[Original]) -> Result<()> {
        Ok(())
    }
    fn checkpoint(&mut self, state: Value) {
        let acts = state["progress"]["running"].is_string();
        let fields = json!({"state":state});
        if acts {
            // Were it lost, the action would run again after a restart.
            let saved = |message| matches!(message, Message::Saved { .. }).then_some(());
            self.link
                .ask("checkpoint", fields, None, Duration::ZERO, false, saved);
        } else {
            self.link.tell("checkpoint", fields);
        }
        self.link.confirm();
    }
    fn compact_lease(&self) -> Result<Box<dyn Any>> {
        Ok(Box::new(()))
    }
    fn check_compaction_claim(&self, input: &str) -> Result<bool> {
        Ok(*self.summarized.borrow() != jarvis_engine::conversation::digest(input))
    }
    fn record_compaction_attempt(&self, input: &str) -> Result<()> {
        self.summarized
            .replace(jarvis_engine::conversation::digest(input));
        Ok(())
    }
    fn backup_for_compaction(&self) -> Result<()> {
        Ok(())
    }
    fn audit(&self, event: &Value) -> Result<()> {
        self.log(event);
        self.link.tell("audit", json!({"event":event}));
        Ok(())
    }
}

impl Clock for Program {
    fn waited(&self) -> Duration {
        self.link.waited()
    }
    fn today(&self) -> String {
        jiff::Timestamp::now()
            .to_zoned_datetime(self.timezone.clone())
            .strftime("%A, %Y-%m-%d")
            .to_string()
    }
}

/// The person, as far as the other side shows and asks.
pub struct Page {
    pub link: Arc<Link>,
    /// Words the user adds are confirmed with the checkpoint that holds them.
    pub checkpoints: bool,
}
impl Interaction for Page {
    fn emit(&mut self, event: Value) {
        self.link.tell("event", json!({"event":event}));
    }
    fn approve(&mut self, request: Value) -> String {
        let hash = jarvis_engine::conversation::digest(&canonical(&request));
        let wanted = hash.clone();
        let ask = json!({"hash":hash,"call":self.link.call(),"action":request});
        let began = Instant::now();
        let answer = self
            .link
            .ask("approve", ask, None, Duration::ZERO, false, |message| {
                let Message::Approval { hash, answer, .. } = message else {
                    return None;
                };
                // An answer for something else counts as a no.
                Some(if hash == wanted {
                    answer
                } else {
                    String::new()
                })
            });
        self.link.log.asked(began.elapsed());
        let offered = |answer: &String| {
            let mut choices = request["choices"].as_array().into_iter().flatten();
            answer != "deny" && choices.any(|choice| choice == answer)
        };
        let Some(answer) = answer.filter(offered) else {
            return "deny".into();
        };
        self.link.approve(hash);
        answer
    }
    fn steering(&self) -> bool {
        self.link.steering()
    }
    fn heard_out(&mut self) -> Option<String> {
        let began = Instant::now();
        let heard = |message| match message {
            Message::Heard { stopped_at, .. } => Some(stopped_at),
            _ => None,
        };
        let settle = Duration::from_millis(500);
        let heard = self
            .link
            .ask("heard_out", json!({}), None, settle, true, heard);
        self.link.wait(began.elapsed());
        heard.flatten()
    }
    fn steer(&mut self) -> Vec<Steer> {
        let words = self.link.steers();
        if !self.checkpoints {
            self.link.confirm();
        }
        words
    }
}

/// Keys in order and no spaces, so the other side can work out the same hash.
fn canonical(value: &Value) -> String {
    let mut value = value.clone();
    value.sort_all_objects();
    value.to_string()
}
