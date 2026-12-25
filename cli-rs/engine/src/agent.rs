//! One request at a time: how it starts, and what it leaves when it ends, stops or fails.
mod arguments;
mod begin;
mod checkpoint;
mod dispatch;
mod intent;
pub(crate) mod notes;
mod prompt;
mod receipts;
mod record;
mod reminders;
mod replies;
mod shown;
mod speech;
mod state;
mod steps;
mod summary;
mod title;
mod window;

use crate::{
    Abilities, Call, Conversation, Given, Host, Interaction, ModelError, Origin, Original,
    SearchLimits, Steer, Submission, asks, claims, clean,
    conversation::{self, digest, id},
    inert, redacted, test_summary, tools,
};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    ops::Range,
    sync::atomic::{AtomicBool, Ordering},
    time::{Duration, Instant},
};

use arguments::{invalid_reason, validate};
use begin::Begin;
pub use begin::{Asked, Ran};
pub use checkpoint::{Since, Unreadable, shorten};
use checkpoint::{interrupted, pending};
use dispatch::page_address;
use jarvis_contracts::TEXTS;
#[cfg(test)]
pub use notes::added;
pub use notes::added_words;
pub use notes::named;
pub use notes::{heard_at, news_of, overheard, woken, woken_by};
pub use receipts::display_outcome;
use receipts::{
    denial, local_receipt, masked, public_receipt, steered_first, tool_event, tool_receipt,
};
use replies::{
    ANSWER_RECORDED, Draft, MAX_PARTS, TYPED_COMMAND, Unlooked, Writing, explicit_answer, guessed,
    joined, looped_at, measured_completion, part_of_reply, picture_message, second_try, typed_call,
};
use speech::Speech;
pub use speech::partial_reply;
use state::Turn;
use steps::{Answered, Limits, More, Silence};
use summary::{Heard, cut, has_calls};
use window::Window;

pub struct ContextEstimate {
    pub percent: usize,
    pub used: usize,
    pub report: String,
}

#[derive(Debug)]
pub struct Cancelled(&'static str);

impl std::fmt::Display for Cancelled {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for Cancelled {}

/// A limit that ended the request. The program around the engine tells them apart by the code.
#[derive(Debug)]
pub struct Ended {
    pub code: &'static str,
    text: &'static str,
}
impl std::fmt::Display for Ended {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.text)
    }
}
impl std::error::Error for Ended {}

/// A request in progress. It outlives `generate`, so one that stops or fails is still kept.
#[derive(Default, Serialize, Deserialize)]
struct Progress {
    state: Turn,
    messages: Vec<Value>, // the instructions, the request, then its work
    #[serde(skip)]
    request: String,
    /// The request as the model reads it.
    #[serde(skip)]
    prompt: String,
    /// Only what the user wrote.
    #[serde(skip)]
    intent_words: String,
    /// How many of the texts from outside came with the request.
    #[serde(skip)]
    given: usize,
    /// What the user added while it ran.
    #[serde(deserialize_with = "crate::host::steers")]
    steers: Vec<Steer>,
    asked: bool, // the model was called for it
    #[serde(skip)]
    recorded: bool, // `record` was reached, whether or not saving worked
    #[serde(skip)]
    ran: Option<(Value, Value)>, // a command the user typed, and its result
    /// An answer that the length limit cut, so far.
    continuation: String,
    continuations: u8,
    step: usize,
    calls: usize,
    corrections: u8,
    blanks: u8,
    cuts: u8,
    /// Where a rejected answer and its correction begin, until a call or an answer follows.
    rejected: Option<usize>,
    guard: claims::Guard,
    #[serde(default)]
    speech: Speech,
    /// The user spoke over an answer that was being said.
    #[serde(default)]
    interrupted: bool,
    /// The action in progress. Its result is unknown if the process ends now.
    running: Option<String>,
    #[serde(default)]
    more: More,
    #[serde(default)]
    silence: Silence,
}
const WORK_BEGINS: usize = 2;
/// One chat and the request in it.
pub struct Runtime<H> {
    pub host: H,
    pub mode: String,
    pub abilities: Abilities,
    pub effort: String,
    /// The effort for the rest of this request, where a tool of the program raised it.
    raised: Option<String>,
    pub vision: bool,
    pub sources: Vec<String>,
    /// How an answer names each of `sources`.
    places: Vec<String>,
    pub receipts: Vec<Value>,
    pub estimated_tps: Option<f64>,
    pub outcome: String,
    /// The last request was stopped before anything came of it, and is the user's again.
    pub given_back: bool,
    pub checks: Vec<Value>,
    /// Tools the program defines itself.
    pub given: Given,
    /// What the last request changed and what was seen of it.
    pub proof: Value,
    pub context: usize,
    pub selected: Option<String>,
    /// Where the request holds words that were heard in what the computer plays (`heard_at`).
    pub heard_parts: Vec<Range<usize>>,
    /// When this process took the request up.
    started: Instant,
    /// When the last answer of the model was asked for.
    step_began: Instant,
    /// Part of an answer is on the screen.
    drafted: bool,
    /// Words that the last process was sent and its checkpoint does not hold.
    late: Vec<Steer>,
    /// How long the request ran before a restart.
    before: Duration,
    /// What the host had waited when `started` was set.
    waited: Duration,
}
impl<H: Host> Runtime<H> {
    pub fn new(host: H, abilities: Abilities, mode: &str, effort: &str) -> Self {
        Self {
            host,
            mode: mode.into(),
            abilities,
            effort: effort.into(),
            raised: None,
            vision: false,
            sources: vec![],
            places: vec![],
            receipts: vec![],
            estimated_tps: None,
            checks: vec![],
            outcome: String::new(),
            given_back: false,
            given: Given::default(),
            proof: Value::Null,
            context: 49152,
            selected: None,
            heard_parts: vec![],
            started: Instant::now(),
            step_began: Instant::now(),
            before: Duration::ZERO,
            waited: Duration::ZERO,
            drafted: false,
            late: vec![],
        }
    }
    pub fn active(&self) -> bool {
        self.host.active()
    }
    /// Whether the mode answers permission questions with yes.
    fn automatic(&self) -> bool {
        matches!(self.mode.as_str(), "yolo" | "yolofr")
    }
    fn schemas(&self, loaded: &[String]) -> Vec<Value> {
        tools::schemas(
            &self.given,
            &self.host.settings(),
            &self.mode,
            self.host.access(),
            &self.abilities,
            &|name| self.host.available(name),
            loaded,
        )
    }
    /// How the model gets a tool that is not among `schemas`, if loading its group brings it.
    fn how_to_load(&self, schemas: &[Value], name: &str) -> Option<String> {
        let has = |schemas: &[Value], name: &str| {
            let mut names = schemas.iter().map(|it| &it["function"]["name"]);
            names.any(|it| it == name)
        };
        if !has(schemas, "use_tools") || has(schemas, name) {
            return None;
        }
        let mut all = self.given.all();
        let tool = all.find(|tool| tool["schema"]["function"]["name"] == name)?;
        let group = tool["group"].as_str()?;
        let loaded = self.schemas(&[group.to_owned()]);
        has(&loaded, name).then(|| crate::openers::not_loaded(name, group))
    }
    /// A tool that is not switched off and could still never be used, with what it needs.
    pub fn unusable(&self) -> Option<(String, String)> {
        tools::unusable(
            &self.given,
            &self.host.settings(),
            self.host.access(),
            &self.abilities,
            &|name| self.host.available(name),
        )
    }
    pub fn report_tests(&self, result: &Value, ui: &mut dyn Interaction) {
        if self.abilities.progress
            && self.host.settings().show_tests
            && let Some(summary) = result["test_tail"].as_str().and_then(test_summary)
        {
            ui.emit(json!({"type":"status","tests":summary,"local_tests":true}));
        }
    }
    pub fn compact_at(&self) -> usize {
        let percent = self.host.settings().compact_percent;
        self.context
            * if (1..=100).contains(&percent) {
                percent
            } else {
                80
            }
            / 100
    }
    pub fn memory_budget(&self) -> usize {
        self.host
            .settings()
            .memory_tokens
            .unwrap_or_else(|| self.context.saturating_sub(12000.min(self.context / 2)))
            .min((self.context as f64 / self.token_ratio().unwrap_or(1.).min(1.)) as usize)
    }
    /// How many tokens the server counted in this chat for each one estimated here.
    pub(crate) fn token_ratio(&self) -> Option<f64> {
        let ratio = self.host.conversation().meta["token_ratio"].as_f64()?;
        Some(ratio.clamp(0.65, 4.2))
    }
    /// How many earlier exchanges this chat has no room for.
    fn left_out(&self) -> usize {
        self.host.conversation().left_out(self.memory_budget() * 3)
    }
    /// What the window would hold with every earlier exchange in it.
    fn whole_use(&self) -> usize {
        let size =
            |limit| crate::conversation::message_chars(&self.host.conversation().messages(limit));
        let more = size(usize::MAX).saturating_sub(size(self.memory_budget() * 3));
        self.context_estimate().used + more.div_ceil(3)
    }
    pub fn context_estimate(&self) -> ContextEstimate {
        let schemas = self.schemas(&[]);
        // The model server's own count, once known, so the figure does not jump when a task ends.
        let ratio = self.token_ratio().unwrap_or(1.);
        let counted = |estimate: usize| (estimate as f64 * ratio).ceil() as usize;
        let fixed = counted(
            (self.system_prompt().chars().count() + json!(schemas).to_string().chars().count())
                .div_ceil(3)
                + 8,
        );
        let budget = self.memory_budget();
        let memory = self
            .host
            .conversation()
            .messages(budget * 3)
            .iter()
            .map(|v| {
                let text = v["content"].as_str().map_or(0, |s| s.chars().count());
                let calls = v
                    .get("tool_calls")
                    .map_or(0, |c| c.to_string().chars().count());
                (text + calls).div_ceil(3) + 8
            })
            .sum::<usize>();
        let memory = counted(memory);
        let used = fixed + memory;
        let percent = ((used as f64 * 100. / self.context.max(1) as f64).round() as usize).min(100);
        let turns = self.host.conversation().turns().len();
        let suffix = if turns == 1 { "" } else { "s" };
        let summary = if self.host.conversation().data["summary"]
            .as_str()
            .is_some_and(|s| !s.is_empty())
        {
            "Summarized"
        } else {
            "No summary"
        };
        let shown = |count: usize| crate::grouped(count as u64);
        let figure = |value: &Value| crate::grouped(value.as_u64().unwrap_or_default());
        let report = format!(
            "Context  {} / {} tokens  ·  {percent}%  ·  {turns} turn{suffix}\nPrompt and tools {}  ·  Memory {} / {}  ·  {summary}",
            shown(used),
            shown(self.context),
            shown(fixed),
            shown(memory),
            shown(budget)
        );
        let mut report = report;
        if let Some(metrics) = self
            .host
            .conversation()
            .active_turns()
            .iter()
            .rev()
            .find_map(|t| t.get("work_metrics"))
        {
            let status = if metrics["failed"] == true {
                "Summary failed"
            } else {
                "Summarized work"
            };
            report.push_str(&format!(
                "\n{status}  {} → {} tokens · {} summary tokens · {} ms",
                figure(&metrics["before"]),
                figure(&metrics["after"]),
                figure(&metrics["summary_tokens"]),
                metrics["elapsed_ms"].as_u64().unwrap_or_default()
            ));
            if let Some(next) = metrics["next_input"].as_u64() {
                report.push_str(&format!(" · Next input {} tokens", crate::grouped(next)));
            }
        }
        let report = crate::figures(&report, &self.host.settings().number_format);
        ContextEstimate {
            percent,
            report,
            used,
        }
    }
    pub fn change_mode(&mut self, mode: &str) -> Result<()> {
        ensure!(
            self.abilities.changes_mode
                && self.mode != "read_only"
                && matches!(mode, "ask" | "auto_edit" | "plan" | "yolo" | "yolofr"),
            "Permission mode is fixed"
        );
        self.host.set_mode(mode);
        self.mode = mode.into();
        Ok(())
    }
    /// Follow a mode that the program around the engine has already checked.
    pub fn follow_mode(&mut self, mode: &str) {
        self.host.set_mode(mode);
        self.mode = mode.into();
    }
    fn effort_now(&self) -> &str {
        self.raised.as_deref().unwrap_or(&self.effort)
    }
    /// Think harder for the rest of the request, never less.
    fn raise(&mut self, effort: &str) {
        let level = |word: &str| {
            jarvis_contracts::EFFORTS
                .iter()
                .position(|(name, _)| *name == word)
        };
        if level(effort) > level(self.effort_now()) {
            self.raised = Some(effort.to_owned());
        }
    }
    pub fn request(&self, messages: &[Value], schemas: &[Value], stream: bool) -> Value {
        let effort = self.effort_now();
        let (reply, think) = self.host.settings().budget(effort);
        let mut req =
            json!({"messages":messages,"max_tokens":reply+think,"reasoning_effort":effort});
        if think == 0 {
            req["chat_template_kwargs"] = json!({"enable_thinking":false});
        } else {
            req["reasoning_budget_tokens"] = json!(think);
        }
        if !schemas.is_empty() {
            req["tools"] = json!(schemas);
            req["tool_choice"] = json!("auto");
        }
        if let Some(selected) = &self.selected {
            req["model"] = json!(selected);
        }
        if let Some(n) = self.host.settings().temperature {
            req["temperature"] = json!(n);
        }
        req["stream"] = json!(stream);
        req
    }
    pub fn turn(
        &mut self,
        input: &str,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<String> {
        self.turn_parts(input, input, &[], Default::default(), cancel, ui)
    }
    /// A turn that began by itself: something beside the chat has news. Nobody wrote anything, so it
    /// permits nothing that needs the user's own words.
    pub fn woken(
        &mut self,
        news: &[String],
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<String> {
        let input = notes::woken(&news.join("\n\n"));
        // As in a request that runs, it counts as text from outside only where all of that does.
        let outside = if self.abilities.strict_targets {
            news
        } else {
            &[]
        };
        self.turn_parts(&input, "", outside, Default::default(), cancel, ui)
    }
    pub fn turn_parts(
        &mut self,
        input: &str,
        typed: &str,
        references: &[String],
        submission: Submission,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<String> {
        let asked = Asked {
            input,
            typed,
            references,
            beside: "",
            overheard: None,
            submission,
            ran: None,
        };
        self.turn_with(asked, cancel, ui)
    }
    pub fn turn_with(
        &mut self,
        asked: Asked<'_>,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<String> {
        self.begin_turn(asked.typed);
        self.attached(&asked);
        self.answer(Progress::default(), Begin::New(asked), cancel, ui)
    }

    fn answer(
        &mut self,
        mut progress: Progress,
        begin: Begin<'_>,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<String> {
        let result = self.generate(&mut progress, begin, cancel, ui);
        self.proof = progress.proof();
        let stopped = cancel.load(Ordering::Acquire)
            || result.as_ref().is_err_and(|error| error.is::<Cancelled>());
        if result.is_err()
            && let Err(error) = self.keep_unfinished(progress, stopped, ui)
        {
            ui.emit(json!({"type":"notice","text":format!("Could not save the unfinished request. {error}")}));
        }
        if self.host.retained() && !self.receipts.is_empty() {
            self.host.finish_turn(result.is_err())?;
            if !self.checks.is_empty() {
                self.checks = self.host.recovery()["checks"]
                    .as_array()
                    .cloned()
                    .unwrap_or_default();
            }
        }
        result
    }

    /// What came with the request is a source for sums, but not what was only heard.
    fn attached(&mut self, asked: &Asked<'_>) {
        if asked.overheard.is_none() {
            for text in asked.references {
                self.host.also_read(text);
            }
        }
    }

    fn begin_turn(&mut self, typed: &str) {
        self.receipts.clear();
        self.raised = None;
        self.estimated_tps = None;
        self.sources.clear();
        self.places.clear();
        self.checks.clear();
        self.outcome = "failed".into();
        self.given_back = false;
        self.before = Duration::ZERO;
        self.drafted = false;
        self.late.clear();
        self.host.begin_turn();
        self.host.user_words(typed);
    }

    /// Run a command the user typed, show its output and let the model say what matters in it.
    /// Returns the text to show and whether that is the literal outcome instead of a reply.
    pub fn direct_command(
        &mut self,
        text: &str,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<(String, bool)> {
        ensure!(self.active(), "Commands are disabled");
        self.begin_turn(text);
        let args =
            json!({"command":text.strip_prefix('!').context("Missing command prefix")?.trim()});
        let result = if self.host.settings().denies("run_command") {
            let result = json!({"ok":false,"reason":"tool_disabled","text":"Commands are disabled","started":false});
            let receipt = tool_receipt("run_command", &args, &result, Duration::ZERO);
            self.host.audit(&receipt)?;
            self.receipts.push(public_receipt(&receipt));
            result
        } else {
            ui.settling(true);
            let result = self.host.execute(
                Call {
                    name: "run_command",
                    args: &args,
                    outside: &[],
                    reviewed: false,
                    automatic: self.automatic(),
                    early: false,
                },
                cancel,
                &mut |q| ui.approve(q),
            );
            ui.settling(false);
            let result = result?;
            self.receipts
                .push(public_receipt(local_receipt(&result, ui)));
            self.host.finish_turn(cancel.load(Ordering::Acquire))?;
            result
        };
        self.report_tests(&result, ui);
        let receipt = &self.receipts[0];
        let cancelled = cancel.load(Ordering::Acquire);
        if !cancelled || display_outcome(receipt) != "cancelled" {
            let mut event = tool_event(
                receipt["attempt"].as_str().unwrap_or_default(),
                &self.host.shown_args(&args),
                &result,
                receipt,
                &self.host.settings().number_format,
            );
            // The answer that follows shows the whole output.
            event["direct"] = json!(true);
            ui.emit(event);
        }
        ensure!(!cancelled, Cancelled("Cancelled"));
        let shown = redacted(&shown::printed(&result));
        if !result["exit_code"].is_i64() {
            return Ok((shown, true));
        }
        ui.emit(json!({"type":"shell_output","text":shown}));
        let progress = Progress {
            ran: Some((args, result)),
            ..Progress::default()
        };
        let begin = Begin::New(Asked {
            input: text,
            typed: text,
            references: &[],
            beside: "",
            overheard: None,
            submission: Submission::default(),
            ran: None,
        });
        let reply = self.answer(progress, begin, cancel, ui)?;
        Ok((reply, false))
    }
    /// Summarize older turns before or during a request. Either way the request goes on.
    fn compact_earlier(&mut self, cancel: &AtomicBool, ui: &mut dyn Interaction) -> Result<()> {
        ui.emit(json!({"type":"progress","phase":"compacting"}));
        let before = self.whole_use();
        let summary = self.compact("", cancel);
        let left_out = self.left_out();
        let text = match summary {
            Ok(true) => "Conversation compacted",
            Ok(false) if left_out == 0 => return Ok(()),
            result => {
                ensure!(
                    self.active() && !cancel.load(Ordering::Acquire),
                    Cancelled("Cancelled")
                );
                if result.is_err() {
                    self.host.verify_revision()?;
                }
                if left_out == 0 {
                    "Could not summarize earlier turns. History unchanged."
                } else {
                    "Could not summarize earlier turns. The oldest are left out, but for short excerpts."
                }
            }
        };
        let quiet = text == "Conversation compacted";
        if self.abilities.steps {
            let after = self.context_estimate().used;
            let trimmed = !quiet && left_out > 0;
            ui.emit(
                json!({"type":"compacted","of":"chat","before":before,"after":after,
                "failed":!quiet && !trimmed,"trimmed":trimmed}),
            );
        }
        let mut notice = json!({"type":"notice","text":text,"quiet":quiet});
        if quiet {
            notice["summary"] = self.host.conversation().data["summary"].clone();
        }
        ui.emit(notice);
        Ok(())
    }
}
/// Characters of one command's output the model reads. More would crowd out its other work.
pub const COMMAND_CHARS: usize = 12000;

#[cfg(test)]
mod checkpoint_tests;
#[cfg(test)]
mod fake;
#[cfg(test)]
mod limits_tests;
#[cfg(test)]
mod plan_tests;
#[cfg(test)]
mod refusal_tests;
#[cfg(test)]
mod replies_tests;
#[cfg(test)]
mod room_tests;
#[cfg(test)]
mod speech_tests;
