//! What the other program may send. An unknown type or field is an error.
use jarvis_engine::{Abilities, Origin, Settings, Steer, given::Definition};
use serde::Deserialize;
use serde_json::{Map, Value};
use std::{collections::HashMap, time::Duration};

pub const VERSION: u64 = 2;

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum Message {
    Hello {
        versions: Vec<u64>,
        /// Lines below it are not logged. Empty means `INFO`.
        #[serde(default)]
        log_level: String,
    },
    Start(Box<Start>),
    /// End a command that runs beside the chat. It may come at any time.
    StopTask {
        id: String,
    },
    /// News that were told while a request was on its way. They wait again.
    Untold {
        news: Vec<String>,
    },
    /// A part of the model's reply, as it arrives.
    ModelDelta {
        request: String,
        id: String,
        delta: Value,
    },
    ModelResult {
        request: String,
        id: String,
        response: Value,
    },
    ModelError {
        request: String,
        id: String,
        text: String,
        #[serde(default)]
        code: String,
        /// The same call can be made again.
        #[serde(default)]
        passing: bool,
        #[serde(default)]
        busy: bool,
    },
    /// The model loads or still answers others. The call begins later than now.
    ModelWaits {
        request: String,
        id: String,
    },
    ToolResult {
        request: String,
        id: String,
        result: Map<String, Value>,
    },
    /// The results of a search that could be opened.
    Pages {
        request: String,
        id: String,
        pages: Vec<Page>,
    },
    /// What the other side says of an edit or command that would run here.
    Checked {
        request: String,
        id: String,
        /// Without it nothing runs, and `text` says why.
        ok: bool,
        #[serde(default)]
        text: String,
        #[serde(default)]
        reason: String,
        /// A command can change nothing in the folder.
        #[serde(default)]
        read_only: bool,
        /// The only folder that a command can change, by its path from the project.
        #[serde(default)]
        folder: Option<String>,
    },
    /// The start of a cut call as arguments of its own. Without them it cannot stand alone.
    CutArgs {
        request: String,
        id: String,
        args: Option<Map<String, Value>>,
    },
    /// The checkpoint before an action is stored, so the action may begin.
    Saved {
        request: String,
        id: String,
    },
    /// The answer was heard to its end, or the user spoke over it. Their words came before this.
    Heard {
        request: String,
        id: String,
        /// The words up to where the user stopped it, if they did.
        stopped_at: Option<String>,
    },
    Approval {
        request: String,
        id: String,
        /// The one from the question. An answer never counts for another action.
        hash: String,
        answer: String,
    },
    /// Only ever the user's own words.
    Steer {
        request: String,
        id: String,
        text: String,
        /// What was heard of the answer they were said over.
        #[serde(default)]
        heard: String,
        /// `user`, `pc_audio` or `own`.
        #[serde(default)]
        origin: Origin,
        #[serde(default)]
        note: String,
        #[serde(default)]
        granted: bool,
        /// With `own`: what the user said themselves in it.
        #[serde(default)]
        typed: String,
        /// With `own`: it came with text from outside.
        #[serde(default)]
        outside: bool,
    },
    Stop {
        request: String,
    },
    /// The sign-in or the access ended. Nothing more may run.
    Revoked {
        request: String,
    },
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Page {
    pub url: String,
    pub text: String,
}

#[derive(Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Side {
    /// In this process, in the folder it was started with.
    Here,
    /// By the program on the other side.
    There,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Offer {
    pub name: String,
    pub runs: Side,
    /// A tool of the other side that the catalog does not have, or has in other words.
    #[serde(default)]
    pub definition: Option<Definition>,
    /// A tool of this process in other words, because the catalog tells of the user's own computer.
    #[serde(default)]
    pub description: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Part {
    pub text: String,
    /// `user`, `own` for the other side's own words, or where the text comes from: one lowercase word.
    pub origin: String,
    /// With `pc_audio`: whose words these are, as the model reads it before them.
    #[serde(default)]
    pub note: String,
    /// With `pc_audio`: the user lets words heard there name what the request acts on. You still
    /// decide on every action.
    #[serde(default)]
    pub granted: bool,
}

impl Start {
    /// Whether the request began with words heard in the computer's own sound and none of the user's.
    pub fn overheard(&self) -> bool {
        let from = |origin: &str| self.parts.iter().any(|part| part.origin == origin);
        from("pc_audio") && !from("user")
    }
    /// Whether the user has not taken such a request over since.
    pub fn still_overheard(&self) -> bool {
        let mut steers = self.resume.iter().flat_map(|resume| &resume.steers);
        self.overheard() && !steers.any(|steer| steer.origin == Origin::User)
    }
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Texts {
    /// In place of the instructions the engine writes itself, handed on unchanged.
    pub system: String,
    pub user: String,
    pub project: String,
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Notes {
    pub everywhere: Vec<String>,
    pub project: Vec<String>,
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Chat {
    pub data: Map<String, Value>,
    pub meta: Map<String, Value>,
    /// How long nobody has used it, for `limits.forget_after`.
    pub idle_ms: u64,
    /// `chat.tried` of the last `finish`: a history that could not be summarized is not tried again.
    pub tried: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Resume {
    pub checkpoint: Value,
    /// Results that arrived after the checkpoint, by the `call` of their `tool_call`.
    #[serde(default)]
    pub finished: HashMap<String, Map<String, Value>>,
    /// The `call` of an `approve` that is still unanswered.
    #[serde(default)]
    pub waiting: Option<String>,
    /// Every `steer` sent to this request, in order. A plain text is the user's.
    #[serde(default, deserialize_with = "jarvis_engine::steers")]
    pub steers: Vec<Steer>,
    /// The text of every `say` since the checkpoint and the last `hush`, in order.
    #[serde(default)]
    pub said: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Start {
    pub request: String,
    /// What the other side calls this request in its own log. Only the log lines here name it.
    #[serde(default)]
    pub log_request: Option<String>,
    pub session: String,
    /// The request, each part with its origin.
    pub parts: Vec<Part>,
    /// Only summarize the chat, with what the user wants kept in mind. There are no parts then.
    #[serde(default)]
    pub compact: Option<String>,
    /// Only have the model read what the next request will begin with. There are no parts then.
    #[serde(default)]
    pub prime: bool,
    /// Data URLs.
    #[serde(default)]
    pub pictures: Vec<String>,
    /// The only tools of this request.
    pub tools: Vec<Offer>,
    pub mode: String,
    pub effort: String,
    /// Tokens the model reads at once.
    pub window: usize,
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default)]
    pub vision: bool,
    #[serde(default)]
    pub abilities: Abilities,
    #[serde(default)]
    pub limits: Limits,
    #[serde(default)]
    pub chat: Chat,
    #[serde(default)]
    pub instructions: Texts,
    #[serde(default)]
    pub notes: Notes,
    /// Commands may go on beside the chat, each for so many seconds. The process then keeps them for the
    /// next request, and has to be kept as well.
    #[serde(default)]
    pub background_s: Option<u64>,
    /// What those commands told since the last request. Alone, without parts, they begin a turn that
    /// nobody asked for with words.
    #[serde(default)]
    pub news: Vec<String>,
    /// Ask the other side before each edit and command here (`check`).
    #[serde(default)]
    pub checks: bool,
    /// What the user's settings keep from every tool here. A name counts wherever it stands on the
    /// way to a file, a path is absolute, and both may hold `*`, `?` and `[a-c]`.
    #[serde(default)]
    pub shut: Shut,
    /// Where the user is, such as `Europe/Paris`.
    #[serde(default)]
    pub timezone: Option<String>,
    #[serde(default)]
    pub resume: Option<Resume>,
    /// A call that already ran for this request, before the model is asked.
    #[serde(default)]
    pub ran: Option<Ran>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Ran {
    pub name: String,
    pub args: Map<String, Value>,
    pub result: Map<String, Value>,
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Shut {
    pub names: Vec<String>,
    pub paths: Vec<String>,
}

/// `Settings` as a message carries it. What is missing keeps the engine's default.
#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Limits {
    reply_tokens: Option<usize>,
    thinking_tokens: Option<usize>,
    thinking_raised_tokens: Option<usize>,
    temperature: Option<f64>,
    request_seconds: Option<u64>,
    command_seconds: Option<i64>,
    max_seconds: Option<u64>,
    max_steps: Option<usize>,
    max_tool_calls: Option<usize>,
    no_progress_calls: Option<usize>,
    tool_text_chars: Option<usize>,
    max_lookups: Option<usize>,
    compact_percent: Option<usize>,
    memory_tokens: Option<usize>,
    keep_work: Option<bool>,
    day_clock: Option<bool>,
    number_format: Option<String>,
    /// Seconds without a request after which the chat is forgotten, and what text from outside marks
    /// in it. Never without a number.
    pub forget_after: u64,
    pub forget_outside_after: u64,
}
impl Limits {
    pub fn settings(self) -> Settings {
        let base = Settings::default();
        let seconds = |given: Option<u64>, base: Duration| {
            given.map_or(base, |n| Duration::from_secs(n.clamp(1, 86400)))
        };
        Settings {
            reply_tokens: self.reply_tokens.unwrap_or(base.reply_tokens),
            thinking_tokens: self.thinking_tokens.unwrap_or(base.thinking_tokens),
            thinking_raised_tokens: self
                .thinking_raised_tokens
                .unwrap_or(base.thinking_raised_tokens),
            temperature: self.temperature.filter(|n| (0.0..=2.0).contains(n)),
            request_timeout: seconds(self.request_seconds, base.request_timeout),
            command_seconds: self.command_seconds.unwrap_or(base.command_seconds),
            max_time: seconds(self.max_seconds, base.max_time),
            max_steps: self.max_steps.unwrap_or(base.max_steps),
            max_tool_calls: self.max_tool_calls.unwrap_or(base.max_tool_calls),
            idle_answers: self.no_progress_calls.or(base.idle_answers),
            result_chars: self
                .tool_text_chars
                .map_or(base.result_chars, |n| n.clamp(500, 200_000)),
            max_lookups: self.max_lookups.unwrap_or(base.max_lookups),
            compact_percent: self.compact_percent.unwrap_or(base.compact_percent),
            memory_tokens: self.memory_tokens.or(base.memory_tokens),
            keep_work: self.keep_work.unwrap_or(base.keep_work),
            day_clock: self.day_clock.unwrap_or(base.day_clock),
            number_format: self.number_format.unwrap_or(base.number_format),
            ..base
        }
    }
}

#[test]
fn every_shared_message_is_understood() {
    let shared: Value =
        serde_json::from_str(include_str!("../../../contracts/engine.json")).unwrap();
    for (kind, shape) in shared["to_engine"].as_object().unwrap() {
        let mut message = shape["required"].clone();
        message["type"] = kind.as_str().into();
        let read = |message: &Value| serde_json::from_value::<Message>(message.clone()).is_ok();
        assert!(read(&message), "{kind}");
        for field in shape["required"].as_object().unwrap().keys() {
            let mut cut = message.clone();
            cut.as_object_mut().unwrap().remove(field);
            assert!(!read(&cut), "{kind} without {field}");
        }
        for (field, example) in shape["optional"].as_object().unwrap() {
            message[field] = example.clone();
        }
        assert!(read(&message), "{kind} with all it may have");
        message["surprise"] = true.into();
        assert!(!read(&message), "{kind}");
    }
}
