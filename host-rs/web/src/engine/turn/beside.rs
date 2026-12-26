//! The calls that the engine leaves to the tools beside it: when each begins, whether it may, and what
//! has to be judged before.

use std::{
    collections::{BTreeSet, HashMap, HashSet, VecDeque},
    sync::Arc,
};

use jarvis_contracts::TEXTS;
use serde_json::{Map, Value};
use tokio::sync::mpsc::{self, UnboundedReceiver, unbounded_channel};

use super::{
    super::{
        filter::{self, Judge, Leaving, Refusal, goes_out, leaving},
        lines::ToolCall,
        tools::{Barred, Call, NoTools, Said, Tools, failed},
    },
    actions::Actions,
    allowed::STOPPED,
    download::{DOWNLOAD, Done, Downloading, Given},
    heard::Unheard,
    kept::Kept,
    lookups::Lookups,
    purpose::Purpose,
};

type Object = Map<String, Value>;

/// Calls of one request that wait or run. The engine makes fewer at once.
const MOST: usize = 8;
const LOOKED_ENOUGH: &str = TEXTS.at("request").at("looked_enough").words();
/// Those that change a file only as the engine read it.
const AS_READ: [&str; 2] = ["artifact_update", "artifact_delete"];

/// A call that the engine would never make.
#[derive(Debug, PartialEq)]
pub struct NotTheEngine;

/// A call that has its result.
#[derive(Debug, PartialEq)]
pub struct Ended {
    pub question: String,
    pub call: String,
    pub result: Object,
}

/// Who judges, if anybody does.
pub struct Judges {
    /// What goes to the web. None for the owner's own requests.
    pub web: Option<Arc<Judge>>,
    /// What is built.
    pub work: Option<Arc<Purpose>>,
}

/// What a call needs to know of the request as it is now.
pub struct Now<'a> {
    /// What searches of the chat listed. Sending it again tells nobody anything new.
    pub listed: &'a HashSet<String>,
    /// The address that one of them listed under a number.
    pub numbered: &'a (dyn Fn(u64) -> Option<String> + Sync),
    /// The files the engine read whole, with their revisions.
    pub whole: &'a (dyn Fn(&str) -> Option<String> + Sync),
    /// What this server knows of outside text in all.
    pub marks: Value,
    pub is_stopped: bool,
}

/// Calls that begin together, once each of them is decided.
#[derive(Default)]
struct Together {
    calls: Vec<ToolCall>,
    refused: HashMap<String, Refusal>,
    /// The questions about them that are open, by number, each with its call.
    judged: HashMap<u64, String>,
}

pub struct Beside {
    pub tools: Tools,
    /// What the tools say.
    pub said: UnboundedReceiver<Said>,
    /// What came of the questions about calls, by number.
    pub answers: UnboundedReceiver<(String, Option<Refusal>)>,
    /// Judges what goes to the web. None for the owner's own requests.
    checks: Option<filter::Checks>,
    /// Judges what is built. None: nobody does.
    purpose: Option<Arc<Purpose>>,
    /// Keeps `answers` open where nothing is judged.
    _judges: mpsc::UnboundedSender<(String, Option<Refusal>)>,
    /// What is downloaded here.
    pub downloads: Downloading,
    /// An action may have run or not, and nobody looked.
    pub is_unsure: bool,
    pub lookups: Arc<Lookups>,
    actions: Arc<Actions>,
    kept: Kept,
    /// The names of the tools that were asked for.
    pub asked: BTreeSet<String>,
    /// Calls under way, by question, each with its tool.
    open: HashMap<String, String>,
    /// Not begun: more calls are to begin with them.
    coming: Vec<ToolCall>,
    /// Not begun: they wait for the results of others.
    held: VecDeque<ToolCall>,
    groups: Vec<Together>,
    /// How many questions there were. The engine could give two calls one name.
    questions: u64,
    /// Outside text that the tools do not know yet.
    heard: Unheard,
    /// Calls that ended here.
    ended: VecDeque<Ended>,
}

impl Beside {
    pub fn new(
        tools: Tools,
        said: UnboundedReceiver<Said>,
        judges_of: Judges,
        downloads: Downloading,
        lookups: Arc<Lookups>,
        actions: Arc<Actions>,
        kept: Kept,
    ) -> Self {
        let (judges, answers) = unbounded_channel();
        Self {
            tools,
            said,
            answers,
            checks: judges_of
                .web
                .map(|judge| filter::Checks::new(judge, judges.clone())),
            _judges: judges,
            purpose: judges_of.work,
            downloads,
            is_unsure: false,
            lookups,
            actions,
            kept,
            asked: BTreeSet::new(),
            open: HashMap::new(),
            coming: Vec::new(),
            held: VecDeque::new(),
            groups: Vec::new(),
            questions: 0,
            heard: Unheard::default(),
            ended: VecDeque::new(),
        }
    }

    /// Has the tools told of a text with the next call.
    pub fn hears(&mut self, row: Value) {
        self.heard.add(row);
    }

    /// Takes a call of the engine. It begins with those that belong to it, once all are here.
    pub fn call(&mut self, call: ToolCall) -> Result<(), NotTheEngine> {
        let mut waiting = self.coming.iter().chain(&self.held);
        let is_there = self.open.contains_key(&call.id) || waiting.any(|it| it.id == call.id);
        if is_there || self.open.len() + self.coming.len() + self.held.len() >= MOST {
            return Err(NotTheEngine);
        }
        let is_last = call.following == 0;
        self.coming.push(call);
        if is_last {
            self.held.extend(self.coming.drain(..));
        }
        Ok(())
    }

    /// Begins what waits, but nothing beyond the last look-ups until their results are here.
    pub async fn starts(&mut self, now: &Now<'_>) -> Result<(), NoTools> {
        if now.is_stopped {
            return Ok(());
        }
        let (mut together, mut asks) = (Together::default(), Vec::new());
        while self.may_begin_next() && !self.lookups.may_be_last(self.open.len()) {
            let Some(call) = self.held.pop_front() else {
                break;
            };
            self.open.insert(call.id.clone(), call.name.clone());
            if self.tools.has(&call.name) {
                self.asked.insert(call.name.clone());
            }
            if let Some(sends) = self.leaves(&call, now) {
                self.questions += 1;
                together.judged.insert(self.questions, call.id.clone());
                asks.push((self.questions.to_string(), sends));
            }
            together.calls.push(call);
        }
        if let Some(checks) = self.checks.as_ref().filter(|_| !asks.is_empty()) {
            self.tools.warm().await?; // What sends nothing need not wait for the answer.
            for (number, sends) in asks {
                checks.ask(number, sends);
            }
            self.groups.push(together);
        } else if !together.calls.is_empty() {
            self.begins(together, now).await?;
        }
        Ok(())
    }

    /// Whether the next call may begin beside those that did. A download runs alone, as everything does
    /// there that changes something.
    fn may_begin_next(&self) -> bool {
        let is_alone = |name: &str| name == DOWNLOAD && self.tools.has(name);
        let is_held_up = self.open.values().any(|name| is_alone(name));
        let next = self.held.front();
        next.is_some_and(|next| !is_held_up && (self.open.is_empty() || !is_alone(&next.name)))
    }

    /// What a call is about to send to the web and somebody must judge first.
    fn leaves(&self, call: &ToolCall, now: &Now<'_>) -> Option<Leaving> {
        // Any other tool does not run, and no more look-ups do either.
        let may_run = self.tools.has(&call.name) && self.lookups.spent().is_none();
        (self.checks.is_some() && may_run)
            .then(|| leaving(&call.name, &call.args, now.listed))
            .flatten()
    }

    /// Notes what was said of a call. All it belongs to begins once nothing of it is judged any more.
    pub async fn judged(
        &mut self,
        number: &str,
        refused: Option<Refusal>,
        now: &Now<'_>,
    ) -> Result<(), NoTools> {
        let number = number.parse().unwrap_or_default();
        let mut groups = self.groups.iter_mut();
        let Some(at) = groups.position(|it| it.judged.contains_key(&number)) else {
            return Ok(()); // The engine withdrew it.
        };
        let together = &mut self.groups[at];
        if let (Some(call), Some(refused)) = (together.judged.remove(&number), refused) {
            together.refused.insert(call, refused);
        }
        self.may_begin(at, now).await
    }

    async fn may_begin(&mut self, at: usize, now: &Now<'_>) -> Result<(), NoTools> {
        if self.groups[at].judged.is_empty() {
            let together = self.groups.remove(at);
            self.begins(together, now).await?;
        }
        Ok(())
    }

    /// Begins calls together, but for those that are refused.
    async fn begins(&mut self, together: Together, now: &Now<'_>) -> Result<(), NoTools> {
        let Together { calls, refused, .. } = together;
        let mut left = Vec::new();
        for call in calls {
            let refusal = refused.get(&call.id).copied();
            let refusal = refusal.or(now.is_stopped.then_some(Refusal::Stopped));
            match refusal {
                Some(refusal) => left.push((call, refusal)),
                None => self.begin(call, now).await?,
            }
        }
        self.tools.begin();
        for (call, refusal) in left {
            self.ends(call, refusal.text(), refusal.reason());
        }
        Ok(())
    }

    async fn begin(&mut self, call: ToolCall, now: &Now<'_>) -> Result<(), NoTools> {
        if call.name == DOWNLOAD && self.tools.has(DOWNLOAD) {
            match self.barred(DOWNLOAD).await {
                Some(Barred { text, reason }) => self.ends(call, &text, reason),
                None => {
                    let number = call.args.get("result").and_then(Value::as_u64);
                    let given = Given {
                        listed: number.and_then(|number| (now.numbered)(number)),
                        is_unsure: self.is_unsure,
                    };
                    self.downloads.begin(call, given);
                }
            }
            return Ok(());
        }
        let ToolCall {
            id,
            call,
            name,
            args,
            ..
        } = call;
        let path = args.get("path").and_then(Value::as_str);
        let read = path.filter(|_| AS_READ.contains(&&*name));
        let read = read.and_then(|path| (now.whole)(path));
        let barred = if self.tools.has(&name) {
            self.barred(&name).await
        } else {
            None // The tools refuse it, and it takes no place.
        };
        let call = Call {
            question: &id,
            call: &call,
            name: &name,
            args: &args,
            read: read.as_deref(),
        };
        let marks = now.marks.clone();
        self.tools
            .start(call, &mut self.heard.0, marks, |_, _| barred)
            .await
    }

    /// Why a tool may not run now. A yes to one that changes something takes a place.
    async fn barred(&self, name: &str) -> Option<Barred> {
        let refusal = self.purpose.as_ref().and_then(|purpose| purpose.refusal());
        if let Some(says) = refusal.filter(|_| self.tools.acts(name) || goes_out(name)) {
            return Some(Barred {
                text: says.to_owned(),
                reason: "blocked",
            });
        }
        if let Some(text) = enough(&self.lookups, &self.kept, name).await {
            return Some(Barred {
                text: text.to_owned(),
                reason: "blocked",
            });
        }
        if !self.tools.acts(name) {
            return None;
        }
        let text = self.kept.takes(&self.actions, name).await?;
        Some(Barred {
            text,
            reason: "action_limit",
        })
    }

    fn ends(&mut self, call: ToolCall, text: &str, reason: &str) {
        self.ended.push_back(Ended {
            question: call.id,
            call: call.call,
            result: failed(text, false, reason),
        });
    }

    /// Has a call stop, or never begin.
    pub async fn cancel(&mut self, question: &str, now: &Now<'_>) -> Result<(), NoTools> {
        self.tools.cancel(question);
        self.downloads.cancel(question);
        let is_it = |call: &ToolCall| call.id == question;
        let mut left: Vec<_> = self.coming.extract_if(.., |call| is_it(call)).collect();
        if let Some(at) = self.held.iter().position(is_it) {
            left.extend(self.held.remove(at));
        }
        let at = self.groups.iter().position(|it| it.calls.iter().any(is_it));
        if let Some(at) = at {
            let together = &mut self.groups[at];
            together.judged.retain(|_, call| call != question);
            left.extend(together.calls.extract_if(.., |call| is_it(call)));
        }
        for call in left {
            self.ends(call, STOPPED, "cancelled");
        }
        match at {
            Some(at) => self.may_begin(at, now).await,
            None => Ok(()),
        }
    }

    /// Has whatever runs stop, and nothing begin any more.
    pub fn stop(&self) {
        self.tools.stop();
        self.downloads.stop();
    }

    /// Takes a download that is over. The tools hear of it before any call that comes after it.
    pub fn fetched(&mut self, done: Done) -> Ended {
        if let Some((path, how)) = done.fetched {
            self.tools.fetched(&path, how);
        }
        Ended {
            question: done.question,
            call: done.call,
            result: done.result,
        }
    }

    /// The next call that ended without the tools.
    pub fn next_ended(&mut self) -> Option<Ended> {
        self.ended.pop_front()
    }

    /// The tool of a call that is over now.
    pub fn over(&mut self, question: &str) -> String {
        self.open.remove(question).unwrap_or_default()
    }
}

/// What is said instead of anything more once a request has looked up enough.
pub async fn enough(lookups: &Lookups, kept: &Kept, name: &str) -> Option<&'static str> {
    kept.capped(name, lookups.spent()?).await;
    Some(LOOKED_ENOUGH)
}
