//! What a running request leaves behind at each step, so another process can take it up.
use super::*;
use super::{begin::with, steps::steered};
use crate::conversation::chat_field;

/// The format. The next one has to read what this one wrote, as a server that is updated hands over
/// running requests: a field added later needs `#[serde(default)]`, and `checkpoint_v1.json` stays.
const VERSION: u64 = 1;
/// Bytes of saved work beyond which the oldest of it is shortened, and what is left of each part.
const MAX_WORK: usize = 4 * 1024 * 1024;
const KEPT: usize = 400;
/// Bytes of the texts that targets and notes are compared with.
const MAX_OUTSIDE: usize = 8 * 1024 * 1024;
const MAX_RESULTS: usize = 4 * 1024 * 1024;

#[derive(Serialize, Deserialize)]
struct Snapshot<P> {
    version: u64,
    progress: P,
    mode: String,
    effort: String,
    raised: Option<String>,
    places: Vec<String>,
    receipts: Vec<Value>,
    checks: Vec<Value>,
    elapsed_ms: u64,
    /// What a summary made in this request changed in the chat.
    chat: Value,
    /// The chat's name and what was measured for it.
    meta: Value,
    refusals: Value,
    /// The user had cancelled the request before this one.
    recovering: bool,
}
const CHAT_KEYS: [&str; 5] = [
    "summary",
    "summary_outside",
    "summary_private",
    "summary_upto",
    "compact_meta",
];
const META_KEYS: [&str; 3] = ["title", "auto_title", "token_ratio"];

/// What the program around the engine knows of the request since a checkpoint.
#[derive(Default)]
pub struct Since {
    /// Results that arrived after the checkpoint, by the identifier of their call.
    pub finished: HashMap<String, Value>,
    /// The call whose approval was still open. It did not run, so the user is asked again.
    pub waiting: Option<String>,
    /// Everything that was added while the request ran, in order.
    pub steers: Vec<Steer>,
    /// What was said aloud since the checkpoint.
    pub said: Vec<String>,
}

/// The request cannot go on from this checkpoint. The chat keeps its words.
#[derive(Debug)]
pub struct Unreadable(&'static str);
impl std::fmt::Display for Unreadable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "This request cannot go on after the restart: {}", self.0)
    }
}
impl std::error::Error for Unreadable {}

/// The request as the model reads it, without its pictures.
fn read_as(messages: &[Value]) -> String {
    let request = messages.get(WORK_BEGINS - 1);
    let words = request.and_then(|message| message["content"].as_str());
    words.unwrap_or_default().to_owned()
}
/// Where the messages end that a later process gets. A rejected answer and its correction are left
/// out, so it asks again from before them.
fn lasting(progress: &Progress) -> usize {
    progress.rejected.unwrap_or(progress.messages.len())
}
/// Whether everything in the user's place is a note of the engine or one of the words the user
/// added, each where the window says it is.
fn own_notes(progress: &Progress, asked: &str, said: bool) -> bool {
    let window = &progress.state.window;
    let work = progress
        .messages
        .get(WORK_BEGINS..lasting(progress))
        .unwrap_or_default();
    let steers: Vec<_> = progress
        .steers
        .iter()
        .map(|text| steered(text, said))
        .collect();
    let known = |message: &Value| match message["role"].as_str() {
        Some("user") => {
            let text = message["content"].as_str();
            text.is_some_and(|text| notes::made_here(text, asked)) || steers.contains(message)
        }
        Some("assistant" | "tool") => true,
        _ => false,
    };
    window.shortened.keys().all(|&at| {
        work.get(at)
            .is_some_and(|message| message["role"] == "tool")
    }) && window.steers.len() == steers.len()
        && window
            .steers
            .iter()
            .zip(&steers)
            .all(|(&at, steer)| work.get(at) == Some(steer))
        && work.iter().chain(&window.notes).all(known)
}

/// Shorten the oldest work until all of it fits: first its thinking, then results and arguments.
/// The newest step stays whole.
pub fn shorten(work: &mut [Value]) {
    let size = |message: &Value| message.to_string().len();
    let mut total: usize = work.iter().map(size).sum();
    let newest = work.iter().rposition(has_calls).unwrap_or(work.len());
    for message in &mut work[..newest] {
        if total <= MAX_WORK {
            return;
        }
        let before = size(message);
        if let Some(fields) = message.as_object_mut() {
            fields.remove("reasoning_content");
        }
        if message["role"] == "tool" {
            shorten_text(&mut message["content"]);
        }
        let calls = message.get_mut("tool_calls").and_then(Value::as_array_mut);
        for call in calls.into_iter().flatten() {
            let arguments = &mut call["function"]["arguments"];
            let read = arguments.as_str().map(serde_json::from_str::<Value>);
            if let Some(Ok(Value::Object(mut fields))) = read {
                fields.values_mut().for_each(shorten_text);
                *arguments = json!(Value::Object(fields).to_string());
            }
        }
        total = total.saturating_sub(before.saturating_sub(size(message)));
    }
}
fn shorten_text(value: &mut Value) {
    if let Some(text) = value.as_str() {
        let short = cut(text, KEPT);
        // What is left out is named, which can take more room than it saves, also once its line
        // breaks are escaped in the arguments of a call.
        if short.len() + 16 < text.len() {
            *value = json!(short);
        }
    }
}

/// The newest of these texts that fit, and whether that is all of them.
fn newest(texts: Vec<&String>, limit: usize) -> (Vec<&String>, bool) {
    let mut room = limit;
    let fits = texts.iter().rev().take_while(|text| {
        let size = json!(text).to_string().len();
        let fits = size <= room;
        room = room.saturating_sub(size);
        fits
    });
    let left_out = texts.len() - fits.count();
    (texts[left_out..].to_vec(), left_out == 0)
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
        let waited = self.host.waited().saturating_sub(self.waited);
        let spent = self.host.instant().saturating_duration_since(self.started);
        self.before + spent.saturating_sub(waited)
    }

    fn snapshot(&self, progress: &Progress) -> Value {
        let mut saved = json!(progress);
        // The instructions and the request with its pictures are made again.
        let work = saved["messages"].as_array_mut().expect("a list");
        for message in work.iter_mut().take(WORK_BEGINS) {
            *message = Value::Null;
        }
        for message in work.iter_mut().filter(|m| m["content"].is_array()) {
            message["content"] = json!(notes::PICTURE_GONE);
        }
        work.truncate(lasting(progress));
        shorten(work);
        saved["rejected"] = Value::Null;
        // The tasks in it are the model's words, which no later process could tell from others.
        let steers: Vec<_> = progress
            .steers
            .iter()
            .map(|text| steered(text, self.abilities.speaks))
            .collect();
        for message in saved["messages"].as_array_mut().into_iter().flatten() {
            if steers.contains(message) {
                continue; // The user can quote it.
            }
            let text = message["content"]
                .as_str()
                .filter(|_| message["role"] == "user");
            if let Some(text) = text
                .and_then(|text| notes::without_tasks(text).or_else(|| notes::without_heard(text)))
            {
                message["content"] = json!(text);
            }
        }
        // A later process would not know another note as the engine's.
        debug_assert!(
            serde_json::from_value(saved.clone()).is_ok_and(|saved| own_notes(
                &saved,
                &read_as(&progress.messages),
                self.abilities.speaks
            )),
            "{saved}"
        );
        let state = &progress.state;
        let read: Vec<_> = state.outside.iter().skip(progress.given).collect();
        let known: HashSet<_> = state.outside.iter().collect();
        let own = state.results.iter().filter(|text| !known.contains(text));
        let (results, all) = newest(own.collect(), MAX_RESULTS);
        saved["state"]["results"] = json!(results);
        saved["state"]["results_cut"] = json!(state.results_cut || !all);
        let (outside, all) = newest(read, MAX_OUTSIDE);
        saved["state"]["outside"] = json!(outside);
        saved["state"]["outside_cut"] = json!(state.outside_cut || !all);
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
            raised: self.raised.clone(),
            places: self.places.clone(),
            receipts: self.receipts.clone(),
            checks: self.checks.clone(),
            elapsed_ms: self.elapsed().as_millis() as u64,
            chat: Value::Object(kept(&conversation.data, &CHAT_KEYS)),
            meta: Value::Object(kept(&conversation.meta, &META_KEYS)),
            refusals: self.host.refusals(),
            recovering: self.host.recovery()["recovering"] == true,
        })
    }

    /// Take up a request from its last checkpoint. The user's words and what came with them are
    /// those given here, whatever the checkpoint says. An action that was running, and of which
    /// `since` says nothing, is reported as unknown and never repeated.
    pub fn resume(
        &mut self,
        snapshot: Value,
        since: Since,
        asked: Asked<'_>,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<String> {
        let mut overheard = asked.overheard.is_some();
        let mut steers = since.steers;
        steers.retain(|steer| steer.joins(&mut overheard));
        let mut request = asked.input.to_owned();
        let mut heard = Heard::of(asked.overheard.is_some(), &self.heard_parts, asked.input);
        for steer in &steers {
            heard.join(&mut request, steer, &self.abilities.person);
        }
        self.begin_turn(asked.typed);
        self.attached(&asked);
        let read = if asked.submission.pictures.is_empty() {
            with(asked.input.to_owned(), asked.beside)
        } else {
            String::new()
        };
        let saved = match self.readable(snapshot, &steers, &read) {
            Ok(saved) => saved,
            Err(why) => {
                let state = Turn {
                    outside: asked.references.to_vec(),
                    ..Turn::default()
                };
                self.record(
                    &request,
                    "Failed before it finished.",
                    &[],
                    &state,
                    Some("failed"),
                )?;
                return Err(Unreadable(why).into());
            }
        };
        let mut progress = saved.progress;
        progress.state.given = self.given.clone();
        progress.state.read_afresh();
        progress.guard.given = self.given.clone();
        progress.guard.status.clone_from(&self.abilities.status);
        progress.guard.typed = !self.abilities.speaks;
        progress.speech.said(since.said);
        if since.waiting.is_some() && progress.running == since.waiting {
            progress.running = None;
        }
        let late = steers.split_off(progress.steers.len());
        progress.intent_words = asked.typed.to_owned();
        let read = std::mem::take(&mut progress.state.outside);
        progress.state.outside = asked.references.to_vec();
        progress.state.overheard = asked.overheard.is_some();
        progress.state.window.heard = heard;
        progress.state.heard = asked.overheard.unwrap_or_default().to_vec();
        for steer in &steers {
            self.count(&mut progress, steer);
        }
        progress.state.outside.extend(read);
        // A call the model made before these gains nothing from them. The chat keeps them in any
        // case, as the request may end before the model reads them.
        self.late = late;
        progress.request = request;
        progress.state.interactive_auto = self.interactive_auto();
        progress.given = asked.references.len();
        if progress.state.outside_cut {
            // Even when nothing of it is left, the request did read some.
            progress.state.outside.push(String::new());
        }
        let conversation = self.host.conversation_mut();
        // A summary made since is drawn from everything the request read. What the chat already
        // says of its summary only ever gets stricter.
        let new = !saved.chat["summary"].is_null()
            && saved.chat["summary"] != conversation.data["summary"];
        for key in CHAT_KEYS.iter().filter(|key| !saved.chat[**key].is_null()) {
            let marked = conversation.data[*key] == true;
            conversation.data[*key] = saved.chat[*key].clone();
            if matches!(*key, "summary_outside" | "summary_private") {
                conversation.data[*key] = json!(marked || saved.chat[*key] == true);
            }
        }
        if new {
            conversation.data["summary_outside"] = json!(true);
            conversation.data["summary_private"] = json!(true);
        }
        for key in META_KEYS.iter().filter(|key| !saved.meta[**key].is_null()) {
            conversation.meta[*key] = saved.meta[*key].clone();
        }
        if let Some(effort) = &saved.raised {
            self.raise(effort);
        }
        self.host.set_mode(&self.mode.clone());
        self.host.restore_refusals(&saved.refusals);
        self.host.go_on(saved.recovering);
        // Only their number counts from here on: an answer names them by it.
        self.sources = vec![String::new(); saved.places.len()];
        self.places = saved.places;
        self.receipts = saved.receipts;
        self.checks = saved.checks;
        let mut asked = asked;
        progress.state.media = std::mem::take(&mut asked.submission.originals);
        progress.state.pictures |= !asked.submission.pictures.is_empty();
        let begin = Begin::Again {
            asked,
            finished: since.finished,
            elapsed: Duration::from_millis(saved.elapsed_ms),
        };
        self.answer(progress, begin, cancel, ui)
    }

    fn readable(
        &self,
        snapshot: Value,
        steers: &[Steer],
        asked: &str,
    ) -> std::result::Result<Snapshot<Progress>, &'static str> {
        if snapshot["version"] != VERSION {
            return Err("its state has another version");
        }
        let saved: Snapshot<Progress> =
            serde_json::from_value(snapshot).map_err(|_| "its state cannot be read")?;
        let progress = &saved.progress;
        let work = progress.messages.get(WORK_BEGINS..);
        if !work.is_some_and(|work| progress.state.window.valid(work))
            || progress.step == 0 && pending(&progress.messages).is_some()
        {
            return Err("its state does not fit together");
        }
        let kept = CHAT_KEYS.iter().map(|key| (*key, &saved.chat[*key]));
        let mut kept = kept.chain(META_KEYS.iter().map(|key| (*key, &saved.meta[*key])));
        if !kept.all(|(key, value)| value.is_null() || chat_field(key, value)) {
            return Err("its state does not fit together");
        }
        if saved.mode != self.mode || saved.effort != self.effort {
            return Err("it ran with another mode or effort");
        }
        // Only the program around the engine knows what the user really wrote.
        let same = |(a, b): (&Steer, &Steer)| {
            // What was heard of an answer is in no checkpoint. A grant is as good as it is now.
            let heard = String::new();
            let granted = b.granted;
            Steer {
                heard,
                granted,
                ..a.clone()
            } == *b
        };
        if steers.len() < progress.steers.len() || !steers.iter().zip(&progress.steers).all(same) {
            return Err("its state holds words the user did not write");
        }
        if progress.rejected.is_some() || !own_notes(progress, asked, self.abilities.speaks) {
            return Err("its state holds words the user did not write");
        }
        Ok(saved)
    }
}
