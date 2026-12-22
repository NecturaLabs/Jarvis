//! What a running request leaves behind at each step, so another process can take it up.
use super::*;

const VERSION: u64 = 1;
/// Characters of saved work beyond which the oldest results are shortened.
const MAX_WORK: usize = 4_000_000;
const KEPT_RESULT: usize = 400;

#[derive(Serialize, Deserialize)]
struct Snapshot<P> {
    version: u64,
    progress: P,
    mode: String,
    effort: String,
    sources: Vec<String>,
    places: Vec<String>,
    receipts: Vec<Value>,
    checks: Vec<Value>,
    elapsed_ms: u64,
    /// What a summary made in this request changed in the chat.
    chat: Value,
    /// The chat's name and what was measured for it.
    meta: Value,
    refusals: Value,
}
const CHAT_KEYS: [&str; 5] = [
    "summary",
    "summary_outside",
    "summary_private",
    "summary_upto",
    "compact_meta",
];
const META_KEYS: [&str; 3] = ["title", "auto_title", "token_ratio"];

/// What became of the action that a checkpoint names as running.
#[derive(Default)]
pub struct Since {
    /// Results that arrived after the checkpoint, by the identifier of their call.
    pub finished: HashMap<String, Value>,
    /// The call whose approval was still open. It did not run, so the user is asked again.
    pub waiting: Option<String>,
}

/// Where the model's last calls stand in the work, and how many of them have a result.
/// None once every call has one.
pub(super) fn pending(messages: &[Value]) -> Option<(usize, usize)> {
    let at = messages.iter().rposition(has_calls)?;
    let calls = messages[at]["tool_calls"].as_array()?.len();
    let done = messages[at..]
        .iter()
        .filter(|m| m["role"] == "tool")
        .count();
    (done < calls).then_some((at, done))
}

/// Whether a tool changes something, so it must never run twice by accident.
pub(super) fn acts(name: &str) -> bool {
    tools::lookup(name).is_some_and(|spec| spec["effect"] == true)
}

/// Stands for the result of an action that was cut off with the process that ran it.
pub(super) fn interrupted() -> Value {
    json!({"ok":false,"started":true,"uncertain":true,"reason":"interrupted",
        "text":"Jarvis restarted while this ran, so its result is unknown. It may have finished, or only in part. Look at what is there before you go on. Do not simply repeat it."})
}

impl<H: Host> Runtime<H> {
    pub(super) fn checkpoint(&mut self, progress: &Progress) {
        if self.abilities.checkpoints {
            let snapshot = self.snapshot(progress);
            self.host.checkpoint(snapshot);
        }
    }

    fn elapsed(&self) -> Duration {
        self.before + self.host.instant().saturating_duration_since(self.started)
    }

    fn snapshot(&self, progress: &Progress) -> Value {
        let mut saved = json!(progress);
        // The instructions and the request with its pictures are made again.
        let work = saved["messages"].as_array_mut().expect("a list");
        for message in work.iter_mut().take(WORK_BEGINS) {
            *message = Value::Null;
        }
        for message in work.iter_mut().filter(|m| m["content"].is_array()) {
            message["content"] = json!("(Earlier screenshot omitted.)");
        }
        let mut size = conversation::message_chars(&work[WORK_BEGINS.min(work.len())..]);
        let newest = work.iter().rposition(has_calls).unwrap_or(0);
        for message in work.iter_mut().take(newest).filter(|m| m["role"] == "tool") {
            if size <= MAX_WORK {
                break;
            }
            if let Some(text) = message["content"].as_str() {
                let short = cut(text, KEPT_RESULT);
                size = size.saturating_sub(text.chars().count() - short.chars().count());
                message["content"] = json!(short);
            }
        }
        let conversation = self.host.conversation();
        let kept = |from: &Value, keys: &[&str]| {
            keys.iter()
                .map(|key| ((*key).to_owned(), from[*key].clone()))
                .collect()
        };
        json!(Snapshot {
            version: VERSION,
            progress: saved,
            mode: self.mode.clone(),
            effort: self.effort.clone(),
            sources: self.sources.clone(),
            places: self.places.clone(),
            receipts: self.receipts.clone(),
            checks: self.checks.clone(),
            elapsed_ms: self.elapsed().as_millis() as u64,
            chat: Value::Object(kept(&conversation.data, &CHAT_KEYS)),
            meta: Value::Object(kept(&conversation.meta, &META_KEYS)),
            refusals: self.host.refusals(),
        })
    }

    /// Take up a request from its last checkpoint. An action that was running, and of which `since`
    /// says nothing, is reported as unknown and never repeated.
    pub fn resume(
        &mut self,
        snapshot: Value,
        since: Since,
        submission: Submission,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<String> {
        ensure!(
            snapshot["version"] == VERSION,
            "This checkpoint is from another version"
        );
        let saved: Snapshot<Progress> =
            serde_json::from_value(snapshot).context("Invalid checkpoint")?;
        let mut progress = saved.progress;
        ensure!(progress.messages.len() >= WORK_BEGINS, "Invalid checkpoint");
        ensure!(
            progress
                .state
                .window
                .valid(&progress.messages[WORK_BEGINS..])
                && progress
                    .rejected
                    .is_none_or(|at| (WORK_BEGINS..=progress.messages.len()).contains(&at)),
            "Invalid checkpoint"
        );
        if since.waiting.is_some() && progress.running == since.waiting {
            progress.running = None;
        }
        self.begin_turn(&progress.intent_words);
        let conversation = self.host.conversation_mut();
        for key in CHAT_KEYS.iter().filter(|key| !saved.chat[**key].is_null()) {
            conversation.data[*key] = saved.chat[*key].clone();
        }
        for key in META_KEYS.iter().filter(|key| !saved.meta[**key].is_null()) {
            conversation.meta[*key] = saved.meta[*key].clone();
        }
        self.mode = saved.mode;
        self.host.set_mode(&self.mode.clone());
        self.host.restore_refusals(&saved.refusals);
        self.effort = saved.effort;
        self.sources = saved.sources;
        self.places = saved.places;
        self.receipts = saved.receipts;
        self.checks = saved.checks;
        progress.state.media = submission.originals;
        let begin = Begin::Again {
            pictures: submission.pictures,
            finished: since.finished,
            elapsed: Duration::from_millis(saved.elapsed_ms),
        };
        self.answer(progress, begin, cancel, ui)
    }
}
