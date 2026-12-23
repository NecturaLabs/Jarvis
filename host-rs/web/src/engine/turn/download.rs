//! `workspace_download`, which the turn does itself and does not leave to the tools beside the engine:
//! what `webchat/toolhost.py` and `webchat/proof.py` do for a call of it, around `workspace::fetch`.

use std::{path::PathBuf, sync::Arc};

use jarvis_contracts::{Json, REPLIES, TEXTS};
use jarvis_gate::{Call, Profile, Room, Settings, Switch, Tool, decide};
use jarvis_operations::{Operation, of_web};
use jarvis_program::words::line;
use jarvis_tools_pc::boundary::Boundary;
use jarvis_tools_web::{client::Client, wire::Later};
use serde_json::{Map, Value, json};
use tokio::{sync::watch, task::JoinSet};

use super::{
    super::{filter::Judge, lines::ToolCall, shut::WORKSPACE, tools::failed},
    allowed::Allowed,
    heard::{FILE, Outside},
    kept::{Kept, LONGEST},
};
use crate::workspace::fetch::{Before, Fetch, How, Leaves, NotSaved};

type Object = Map<String, Value>;

pub const DOWNLOAD: &str = "workspace_download";
const REFUSED: Json = Json::new(include_str!("../../../../../contracts/gate.json"))
    .at("web")
    .at("refused");
const UNSURE: &str = REFUSED.at("unsure").words();
/// Said of a file that was no part of the site the user asked for. The site is no less finished for it.
const APART: &str = REFUSED.at("artifact").words();
const HOW: [&str; 5] = Json::new(REPLIES).at("failed_call").list();
const UNCERTAIN: Json = Json::new(REPLIES).at("uncertain_call");
/// The home of a request's sandbox.
const HOME: &str = "/profile/home";

/// What a request may download with, and where to.
pub struct Downloads {
    pub operation: Operation,
    pub kept: Kept,
    pub allowed: Arc<Allowed>,
    pub outside: Arc<Outside>,
    /// None: nobody judges where the owner's own requests go.
    pub judge: Option<Arc<Judge>>,
    /// The connections of this request alone.
    pub client: Client,
    pub boundary: Boundary,
    pub workspace: PathBuf,
    /// What keeps the workspace where it is.
    pub held: Arc<dyn Send + Sync>,
}

/// What a download is given of the request as it is when it begins.
pub struct Given {
    /// The search result that the call names by its number.
    pub listed: Option<String>,
    /// An action before it may have run or not, and nobody looked.
    pub is_unsure: bool,
}

/// A download that is over.
#[derive(Debug)]
pub struct Done {
    pub question: String,
    pub call: String,
    pub result: Object,
    /// Its file and what became of that, for the tools beside the engine. None: it never came to that.
    pub fetched: Option<(String, &'static str)>,
}

struct Asks<'a>(Option<&'a Judge>);

impl Leaves for Asks<'_> {
    fn why_not<'a>(&'a self, address: &'a str) -> Later<'a, String> {
        Box::pin(async move {
            let Some(judge) = self.0 else {
                return String::new();
            };
            let said = judge.links(&[address.to_owned()]).await;
            let said = said.into_iter().next().flatten();
            said.map_or("", |refused| refused.text()).to_owned()
        })
    }
}

/// The rules for the files of a chat's workspace, as the request's sandbox names its folders. `deny` is
/// what the settings shut.
pub fn boundary(deny: Vec<String>) -> Boundary {
    Boundary {
        home: HOME.into(),
        read_roots: vec![WORKSPACE.into()],
        write_roots: vec![WORKSPACE.into()],
        deny,
        workspace: Some(WORKSPACE.into()),
        opens_every_name: true,
        ..Boundary::default()
    }
}

/// A result as the tools beside the engine give it (`enginelink.told`).
fn told(is_ok: bool, text: &str, reason: &str) -> Object {
    let result = json!({
        "ok": is_ok,
        "text": text,
        "origin": "own",
        "note": "",
        "reason": reason,
        "acted": is_ok,
        "uncertain": false,
        "truncated": false,
        "pictures": [],
    });
    let mut result = result.as_object().cloned().unwrap_or_default();
    if reason.is_empty() {
        result.shift_remove("reason");
    }
    result
}

fn no(how: How, text: &str, reason: &'static str) -> NotSaved {
    NotSaved {
        how,
        text: text.to_owned(),
        reason,
        is_data: false,
    }
}

/// How a call went on after the gate let it through.
enum Went {
    Through(Result<String, NotSaved>),
    /// The user's words do not have it, and why in one word.
    Unasked(String, String),
}

impl Downloads {
    pub fn tool() -> Operation {
        of_web(DOWNLOAD).expect("contracts/operations has the download")
    }

    async fn note(&self, line: Value) {
        self.kept.noted(DOWNLOAD, line).await;
    }

    /// Does one call. Its place among the actions is taken, and somebody judged what it sends.
    async fn run(
        &self,
        args: &Object,
        given: &Given,
        stop: watch::Receiver<bool>,
    ) -> (Object, Option<&'static str>) {
        let args = match self.operation.check(&args.clone().into()) {
            Ok(args) => args,
            Err(why) => {
                self.note(json!({"event": "tool_rejected", "reason": why}))
                    .await;
                let said = format!("{}: {why}", HOW[2]);
                return (told(false, &said, "invalid"), None);
            }
        };
        let decision = decide(&self.asked(&args), &[]);
        let mut action = Value::Null;
        for mut line in decision.lines {
            if line["event"] == "tool_call" {
                action = line["action"].clone();
                line = json!({"event": "tool_call", "args": line["args"], "action": action});
            }
            self.note(line).await;
        }
        if let Some(refusal) = decision.refusal {
            return (told(false, &refusal.text, &refusal.category), None);
        }
        let went = self.goes_on(&args, given, stop).await;
        self.ended(&args, &action, went).await
    }

    fn asked(&self, args: &Object) -> Call {
        let operation = &self.operation;
        let targets = operation.target_arguments().into_iter();
        Call {
            tool: Tool {
                name: DOWNLOAD.to_owned(),
                known: true,
                side_effect: operation.side_effect,
                sends_out: operation.sends_out,
                targets: targets.map(str::to_owned).collect(),
                hashed: operation.hashed.clone(),
                ..Tool::default()
            },
            args: args.clone(),
            bound: None,
            asked: String::new(),
            place: None,
            request: self.outside.known(),
            settings: Settings {
                class: Switch::Safe, // Else it was not offered.
                profile: Profile::Live,
                web_root: WORKSPACE.to_owned(),
                actions: Room {
                    limit: 0,
                    window_s: 0.into(),
                    full: false, // It has its place.
                },
            },
        }
    }

    async fn goes_on(&self, args: &Object, given: &Given, mut stop: watch::Receiver<bool>) -> Went {
        let works = async {
            let allowed = self.allowed.answer(DOWNLOAD, args).await;
            if allowed["ok"] != true {
                let words = |name: &str| allowed[name].as_str().unwrap_or_default().to_owned();
                return Err(Went::Unasked(words("text"), words("reason")));
            }
            if given.is_unsure {
                return Err(Went::Through(Err(no(How::Refused, UNSURE, ""))));
            }
            let request = self.outside.known();
            let (words, listed) = (request.owner(), |_| given.listed.clone());
            let fetch = Fetch {
                before: Before {
                    is_allowed: true,
                    is_counted: true,
                },
                client: &self.client,
                leaves: &Asks(self.judge.as_deref()),
                // `Beside::leaves` had it judged, unless a search that was allowed listed it.
                is_judged: true,
                is_named_outside: &|path| {
                    jarvis_gate::names_a_file(path, WORKSPACE, &request).is_some()
                },
                is_asked: true, // Nothing else begins a request of Jarvis Web.
                words: &words,
                listed: &listed,
                root: &self.workspace,
                held: self.held.clone(),
                boundary: &self.boundary,
            };
            let saving = fetch.begin(args).await;
            saving.map_err(|no| Went::Through(Err(no)))
        };
        let saving = tokio::select! {
            biased;
            saving = works => saving,
            _ = stop.wait_for(|is_set| *is_set) => Err(Went::Through(Err(NotSaved::stopped()))),
        };
        let saving = match saving {
            Ok(saving) => saving,
            Err(went) => return went,
        };
        let stopped = async {
            if stop.wait_for(|is_set| *is_set).await.is_err() {
                std::future::pending().await // Nobody can stop it any more.
            }
        };
        Went::Through(saving.end(stopped).await)
    }

    /// Keeps how it ended, and says it as `jarvis/failures.py` does.
    async fn ended(
        &self,
        args: &Object,
        action: &Value,
        went: Went,
    ) -> (Object, Option<&'static str>) {
        let (how, text, reason, is_data) = match went {
            Went::Through(Ok(text)) => {
                self.note(json!({"event": "tool_result", "action": action, "ok": true}))
                    .await;
                return (told(true, &text, ""), Some("saved"));
            }
            Went::Through(Err(no)) => (no.how, no.text, no.reason.to_owned(), no.is_data),
            Went::Unasked(text, reason) => (How::Refused, text, reason, false),
        };
        let kept: String = text.chars().take(LONGEST).collect();
        if how == How::Uncertain {
            self.note(json!({"event": "tool_uncertain", "action": action, "error": text}))
                .await;
            let what = self.operation.summary(args);
            let what = what.unwrap_or_else(|| UNCERTAIN.at("what").words().to_owned());
            let reason = format!("{} ({what})", UNCERTAIN.at("reason").words());
            let said = line(HOW[3], &reason, UNCERTAIN.at("step").words());
            let mut result = told(false, &said, "");
            result.insert("uncertain".to_owned(), true.into());
            return (result, Some("unsure"));
        }
        let is_refused = how == How::Refused;
        let is_blocked = is_refused || reason == "blocked";
        let event = if is_blocked {
            "tool_blocked"
        } else {
            "tool_failed"
        };
        self.note(json!({"event": event, "action": action, "error": kept}))
            .await;
        let is_apart = text == APART;
        let (begins, usual) = if is_refused {
            (HOW[0], "denied")
        } else {
            (HOW[1], "failed")
        };
        let reason = if reason.is_empty() { usual } else { &reason };
        let result = if is_data {
            let mut result = told(false, &format!("{begins}: {text}"), reason);
            result.insert("origin".to_owned(), FILE.into());
            result
        } else {
            told(false, &line(begins, &text, ""), reason)
        };
        (result, (!is_apart).then_some("unsaved"))
    }
}

/// The one that is under way.
struct Under {
    question: String,
    call: String,
    path: String,
    stop: watch::Sender<bool>,
}

/// A request's downloads, one after the other.
pub struct Downloading {
    does: Arc<Downloads>,
    /// They end with this at the latest.
    works: JoinSet<(Object, Option<&'static str>)>,
    under: Option<Under>,
}

impl Downloading {
    pub fn new(does: Downloads) -> Self {
        Self {
            does: does.into(),
            works: JoinSet::new(),
            under: None,
        }
    }

    pub fn begin(&mut self, call: ToolCall, given: Given) {
        let path = call.args.get("path").and_then(Value::as_str);
        let stop = watch::Sender::new(false);
        let (does, stopped) = (self.does.clone(), stop.subscribe());
        self.under = Some(Under {
            question: call.id,
            call: call.call,
            path: path.unwrap_or_default().to_owned(),
            stop,
        });
        let args = call.args;
        self.works
            .spawn(async move { does.run(&args, &given, stopped).await });
    }

    /// Has the one under way stop, if it is this one.
    pub fn cancel(&self, question: &str) {
        if let Some(under) = self.under.as_ref().filter(|it| it.question == question) {
            under.stop.send_replace(true);
        }
    }

    pub fn stop(&self) {
        if let Some(under) = &self.under {
            under.stop.send_replace(true);
        }
    }

    /// The next one that is over. Whoever stops waiting for it loses nothing.
    pub async fn next(&mut self) -> Done {
        let Some(done) = self.works.join_next().await else {
            return std::future::pending().await;
        };
        let Some(under) = self.under.take() else {
            return std::future::pending().await; // Each of them is one that began.
        };
        let (result, how) = done.unwrap_or_else(|_| {
            // Nobody knows how far it came.
            let lost = const { TEXTS.at("tools").at("lost").words() };
            (failed(lost, true, "cancelled"), Some("unsure"))
        });
        Done {
            question: under.question,
            call: under.call,
            result,
            fetched: how.map(|how| (under.path, how)),
        }
    }

    /// Stops the one under way and waits until it is recorded how it ended. A stop takes two seconds at
    /// most ([`crate::workspace::fetch::Saving::end`]).
    pub async fn end(&mut self) {
        self.stop();
        while self.works.join_next().await.is_some() {}
    }
}
