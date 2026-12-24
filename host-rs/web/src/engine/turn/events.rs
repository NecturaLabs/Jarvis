//! What a request tells while it runs. What the engine says of it is checked before anyone gets
//! it.

use std::time::{Duration, Instant};

use base64::{Engine as _, prelude::BASE64_STANDARD};
use jarvis_contracts::{CHOICES, Json, LIMITS, TEXTS};
use jarvis_outgoing::text::is_printable;
use serde_json::{Map, Value, json};
use tokio::sync::{mpsc, oneshot};

use super::{super::calls::Written, steps::Steps};
use crate::{shown::Shown, store::usage::Spent};

type Object = Map<String, Value>;

const MOST_NUMBER: i64 = 1_000_000_000;
/// How often an estimate of the context is told at most.
const ESTIMATES: Duration = Duration::from_millis(250);
/// How often the page hears how far an answer is.
const PROGRESS: Duration = Duration::from_millis(200);
const STEPS: Json = LIMITS.at("trace");
const MOST_STEPS: u64 = STEPS.at("calls").whole() as u64;
const LONGEST_THOUGHT: usize = STEPS.at("thought_characters").whole();
/// What `Shown::cut` adds to a text that was cut.
const NOTE: usize = 64;
const TODO: Json = LIMITS.at("todo");
const MOST_TODOS: usize = TODO.at("items").whole();
const LONGEST_TODO: usize = TODO.at("characters").whole();
const STATUSES: [&str; 3] = CHOICES.at("todo_status").names();
const COMPACTING: &str = TEXTS.at("compaction").at("running").words();
/// Of steps and of ticks. Only a program that runs away sends more.
const MOST_OF_A_KIND: u64 = 1_000_000;
/// All the steps and ticks of a request.
const MOST_BYTES: usize = 48 * 1024 * 1024;
const LONGEST_PICTURE: usize = LIMITS.at("reply_picture").at("bytes").whole();
const LONGEST_CAPTION: usize = 300;
const NO_CAPTION: &str = "Image from the web";
/// Pictures of one reply.
const MOST_PICTURES: usize = LIMITS.at("picture").at("per_message").whole();
/// How each kind of picture begins.
const PICTURES: [(&[u8], &str); 2] = [
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
];
const MOST_RATE: f64 = 100_000.0;
const THOUSAND: usize = 1000;

/// What is told of a request, in order.
#[derive(Debug)]
pub enum TurnEvent {
    Step(Object),
    Context(Object),
    Compacted(Object),
    Todos(Vec<Value>),
    /// How many of the words added meanwhile the engine has taken.
    Steered(usize),
    /// How many requests are before this one, while it waits long for the model. None: no more.
    ModelWait(Option<usize>),
    /// From where a restart goes on. The request goes on once it is kept.
    Checkpoint(Object, oneshot::Sender<()>),
    Spent(Spent),
    /// A picture that a tool shows in the reply. Whoever keeps it has yet to open it.
    Picture(Picture),
}

/// A picture as a tool gave it: no longer than one may be, and begun as its kind begins.
#[derive(Clone, Debug, PartialEq)]
pub struct Picture {
    pub caption: String,
    pub mime: &'static str,
    pub data: Vec<u8>,
}

fn picture(data: &Value, caption: Option<&Value>) -> Option<Picture> {
    let data = data.as_str()?;
    if data.len() > LONGEST_PICTURE.div_ceil(3) * 4 {
        return None;
    }
    let data = BASE64_STANDARD.decode(data).ok()?;
    let mut kinds = PICTURES.into_iter();
    let (_, mime) = kinds.find(|(start, _)| data.starts_with(start))?;
    let caption = caption.and_then(Value::as_str).unwrap_or_default();
    let caption: String = caption.chars().take(LONGEST_CAPTION).collect();
    let caption: String = caption.chars().filter(|c| is_printable(*c)).collect();
    (data.len() <= LONGEST_PICTURE).then(|| Picture {
        caption: if caption.is_empty() {
            NO_CAPTION.to_owned()
        } else {
            caption
        },
        mime,
        data,
    })
}

/// The receiver is gone: nobody follows the request any more, and it ends.
#[derive(Debug, PartialEq)]
pub struct Unheard;

pub struct Events {
    to: mpsc::Sender<TurnEvent>,
    pub(super) shown: std::sync::Arc<Shown>,
    context: Option<(Object, Instant)>,
    progress: Option<Instant>,
    /// Steps told so far, and their numbers.
    steps: u64,
    ticks: u64,
    bytes: usize,
    pictures: usize,
    /// The number of the last step.
    pub(super) count: u64,
    pub(super) open: Steps,
}

fn number(value: Option<&Value>, least: i64) -> Option<i64> {
    let number = value?.as_i64();
    number.filter(|number| (least..=MOST_NUMBER).contains(number))
}

/// A reading of the context: the tokens used, the window, and whether `used` is an estimate.
fn clean_context(
    used: Option<&Value>,
    window: Option<&Value>,
    is_estimate: bool,
) -> Option<Object> {
    let (used, window) = (number(used, 0)?, number(window, 1)?);
    let reading = [
        ("used", used.into()),
        ("window", window.into()),
        ("estimated", is_estimate.into()),
    ];
    Some(named(reading))
}

fn named<const N: usize>(fields: [(&str, Value); N]) -> Object {
    let fields = fields.into_iter();
    fields
        .map(|(name, value)| (name.to_owned(), value))
        .collect()
}

/// How large the context was before and after it was made smaller.
fn clean_compacted(event: &Object) -> Option<Object> {
    let count = |name| number(event.get(name), 0);
    let mut kept = named([
        ("before", count("before")?.into()),
        ("after", count("after")?.into()),
    ]);
    let is = |name| event.get(name) == Some(&Value::Bool(true));
    for (name, holds) in [
        (
            "conversation",
            event.get("of").is_some_and(|of| of == "chat"),
        ),
        ("trimmed", is("trimmed")),
        ("failed", is("failed")),
    ] {
        if holds {
            kept.insert(name.to_owned(), true.into());
        }
    }
    Some(kept)
}

impl Events {
    pub fn new(to: mpsc::Sender<TurnEvent>, shown: std::sync::Arc<Shown>) -> Self {
        Self {
            to,
            shown,
            context: None,
            progress: None,
            steps: 0,
            ticks: 0,
            bytes: 0,
            pictures: 0,
            count: 0,
            open: Steps::default(),
        }
    }

    pub async fn tell(&self, event: TurnEvent) -> Result<(), Unheard> {
        self.to.send(event).await.map_err(|_| Unheard)
    }

    /// Returns once a checkpoint is kept.
    pub async fn keep(&self, state: Object) -> Result<(), Unheard> {
        let (kept, is_kept) = oneshot::channel();
        self.tell(TurnEvent::Checkpoint(state, kept)).await?;
        is_kept.await.map_err(|_| Unheard)
    }

    /// Tells of a picture for the reply, unless it is none or there were enough.
    pub async fn picture(&mut self, data: &Value, caption: Option<&Value>) -> Result<(), Unheard> {
        if self.pictures >= MOST_PICTURES {
            return Ok(());
        }
        self.pictures += 1;
        match picture(data, caption) {
            Some(picture) => self.tell(TurnEvent::Picture(picture)).await,
            None => Ok(()),
        }
    }

    /// Tells a step, unless there were too many.
    pub async fn step(&mut self, step: Object) -> Result<(), Unheard> {
        let size = serde_json::to_string(&step).map_or(0, |step| step.chars().count());
        let is_tick = step.get("kind").is_some_and(|kind| kind == "progress");
        let count = if is_tick {
            &mut self.ticks
        } else {
            &mut self.steps
        };
        if self.bytes + size > MOST_BYTES || *count >= MOST_OF_A_KIND {
            return Ok(());
        }
        *count += 1;
        self.bytes += size;
        self.tell(TurnEvent::Step(step)).await
    }

    /// The thinking of one answer, and how long it took.
    pub async fn thought(&mut self, text: &str, took: Duration) -> Result<(), Unheard> {
        let text = jarvis_settings::words::strip(text);
        if text.is_empty() || self.count >= MOST_STEPS {
            return Ok(());
        }
        self.count += 1;
        let clean = self.shown.cut(text, LONGEST_THOUGHT).unwrap_or_default();
        if clean.is_empty() || clean.chars().count() > LONGEST_THOUGHT + NOTE {
            return Ok(());
        }
        let step = named([
            ("kind", "thought".into()),
            ("step_id", self.count.into()),
            ("text", clean.into()),
            (
                "seconds",
                ((took.as_secs_f64() * 10.0).round_ties_even() / 10.0).into(),
            ),
        ]);
        self.step(step).await
    }

    /// How far the answer is that is being written, the `step`th of the request.
    pub async fn progress(&mut self, written: Option<Written>, step: u64) -> Result<(), Unheard> {
        let is_soon = self.progress.is_some_and(|told| told.elapsed() < PROGRESS);
        let Some(written) = written.filter(|it| it.doing != "reply" && !is_soon) else {
            return Ok(());
        };
        self.progress = Some(Instant::now());
        let label = if written.doing == "thinking" {
            "Thinking"
        } else {
            "Preparing an action"
        };
        let tokens = written.tokens;
        #[expect(clippy::cast_precision_loss, reason = "no answer is that long")]
        let count = if tokens >= THOUSAND {
            format!("{:.1}k", tokens as f64 / THOUSAND as f64)
        } else {
            tokens.to_string()
        };
        let mut tick = named([
            ("kind", "progress".into()),
            ("label", label.into()),
            ("tokens", count.into()),
        ]);
        if let Some(rate) = written.rate.filter(|rate| *rate > 0.0) {
            tick.insert("rate".to_owned(), format!("{rate:.0} tok/s").into());
        }
        tick.insert("step".to_owned(), step.into());
        self.step(tick).await
    }

    pub async fn compacting(&mut self) -> Result<(), Unheard> {
        let step = named([("kind", "status".into()), ("label", COMPACTING.into())]);
        self.step(step).await
    }

    pub async fn compacted(&mut self, event: &Object) -> Result<(), Unheard> {
        match clean_compacted(event) {
            Some(kept) => self.tell(TurnEvent::Compacted(kept)).await,
            None => Ok(()),
        }
    }

    /// Tells how full the context is: an estimate only now and then, and nothing twice.
    pub async fn context(&mut self, event: &Object, is_estimate: bool) -> Result<(), Unheard> {
        let (used, window) = (event.get("used"), event.get("window"));
        let Some(reading) = clean_context(used, window, is_estimate) else {
            return Ok(());
        };
        if let Some((last, told)) = &self.context
            && (*last == reading || is_estimate && told.elapsed() < ESTIMATES)
        {
            return Ok(());
        }
        self.context = Some((reading.clone(), Instant::now()));
        self.tell(TurnEvent::Context(reading)).await
    }

    /// The plan of the engine as a list of things to do.
    pub async fn todos(&mut self, event: &Object) -> Result<(), Unheard> {
        let rows = event.get("entries").and_then(Value::as_array);
        let rows = rows.into_iter().flatten().filter(|row| row.is_object());
        let rows: Option<Vec<_>> = rows.map(|row| self.todo(row)).collect();
        match rows.filter(|rows| rows.len() <= MOST_TODOS) {
            Some(rows) => self.tell(TurnEvent::Todos(rows)).await,
            None => Ok(()),
        }
    }

    fn todo(&self, row: &Value) -> Option<Value> {
        let content = jarvis_settings::words::strip(row["content"].as_str()?);
        let status = row["status"].as_str().filter(|it| STATUSES.contains(it))?;
        let content = Some(content).filter(|it| !it.is_empty())?;
        let content = self.shown.cut(content, LONGEST_TODO).ok()?;
        Some(json!({"content": content, "status": status}))
    }
}

/// The numbers of a request, for its reply.
pub fn stats(tokens: f64, seconds: f64, context: Option<(&Object, bool, usize)>) -> Object {
    let mut stats = Object::new();
    let rate = tokens / seconds;
    if rate > 0.0 && rate < MOST_RATE {
        let rate = (rate * 10.0).round_ties_even() / 10.0;
        stats.insert("tps".to_owned(), rate.into());
    }
    let reading = context.and_then(|(event, is_estimate, turns)| {
        let whole = |name| event.get(name).and_then(Value::as_u64);
        let (used, window) = (whole("used")?, whole("window").filter(|it| *it > 0)?);
        let mut kept = named([
            ("used", used.into()),
            ("window", window.into()),
            ("turns", turns.into()),
        ]);
        if is_estimate {
            kept.insert("estimated".to_owned(), true.into());
        }
        Some(kept)
    });
    if let Some(reading) = reading {
        stats.insert("context".to_owned(), reading.into());
    }
    stats
}

/// What the check of the user's words tells of itself.
pub fn intent(metrics: &Object) -> Option<Object> {
    const FIELDS: [&str; 6] = [
        "status",
        "finish",
        "calls",
        "elapsed_ms",
        "prompt_tokens",
        "completion_tokens",
    ];
    const STATUSES: [&str; 10] = [
        "read",
        "command",
        "shell",
        "files",
        "change",
        "cutoff",
        "invalid",
        "cancelled",
        "timeout",
        "failed",
    ];
    let status = metrics.get("status").and_then(Value::as_str)?;
    if !STATUSES.contains(&status) {
        return None;
    }
    let kept = metrics.iter();
    let kept = kept.filter(|(name, value)| {
        let is_number = number(Some(value), 0).is_some();
        FIELDS.contains(&name.as_str()) && (value.is_string() || is_number)
    });
    let kept: Object = kept
        .map(|(name, value)| (name.clone(), value.clone()))
        .collect();
    ["status", "finish"]
        .iter()
        .all(|name| kept.contains_key(*name))
        .then_some(kept)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_check_of_the_words_tells_only_what_is_known() {
        let told = |status: &str| {
            let metrics = json!({"status": status, "finish": "stop", "calls": 2, "more": 1});
            intent(metrics.as_object().unwrap()).map(Value::from)
        };
        let whole = json!({"status": "read", "finish": "stop", "calls": 2});
        assert_eq!(told("read"), Some(whole));
        assert_eq!(told("what they wrote"), None);
    }

    fn events() -> (Events, mpsc::Receiver<TurnEvent>) {
        let told = json!({"private": ["/srv/secret"], "receipt_label": "Done", "receipt": "^$"});
        let shown = Shown::new(serde_json::from_value(told).unwrap()).unwrap();
        let (to, told) = mpsc::channel(4);
        (Events::new(to, shown.into()), told)
    }

    fn object(value: Value) -> Object {
        value.as_object().cloned().unwrap()
    }

    #[tokio::test]
    async fn a_reply_shows_a_few_pictures_that_are_some() {
        let (mut events, mut told) = events();
        let jpeg = [b"\xff\xd8\xff".as_slice(), b"a tide"].concat();
        let good = json!(BASE64_STANDARD.encode(&jpeg));
        let caption = json!(format!("High\u{202e} water{}", "!".repeat(400)));
        events.picture(&good, Some(&caption)).await.unwrap();
        for bad in [
            json!("%"),
            json!(5),
            json!(BASE64_STANDARD.encode("GIF89a")),
        ] {
            events.picture(&bad, None).await.unwrap();
        }
        events.picture(&good, None).await.unwrap(); // one too many
        drop(events);
        let Some(TurnEvent::Picture(picture)) = told.recv().await else {
            panic!("no picture was told");
        };
        assert_eq!((picture.mime, picture.data), ("image/jpeg", jpeg));
        assert!(picture.caption.starts_with("High water!"));
        assert_eq!(picture.caption.chars().count(), LONGEST_CAPTION - 1);
        assert!(told.recv().await.is_none());
    }

    #[tokio::test]
    async fn the_context_is_told_once_and_never_as_nonsense() {
        let (mut events, mut told) = events();
        for (used, is_estimate) in [(5, true), (6, true), (5, false), (5, false)] {
            let event = object(json!({"used": used, "window": 10}));
            events.context(&event, is_estimate).await.unwrap();
        }
        for bad in [
            json!({"used": -1, "window": 10}),
            json!({"used": 1, "window": 0}),
            json!({}),
        ] {
            events.context(&object(bad), false).await.unwrap();
        }
        drop(events);
        let mut seen = Vec::new();
        while let Some(TurnEvent::Context(reading)) = told.recv().await {
            seen.push(Value::from(reading));
        }
        let reading = |is_estimate| json!({"used": 5, "window": 10, "estimated": is_estimate});
        assert_eq!(seen, [reading(true), reading(false)]);
    }

    #[tokio::test]
    async fn a_plan_is_shown_whole_or_not_at_all() {
        let (mut events, mut told) = events();
        let row = |content: &str, status: &str| json!({"content": content, "status": status});
        let good = json!({"entries": [row(" Read /srv/secret ", "pending"), "x"]});
        events.todos(&object(good)).await.unwrap();
        for bad in [
            json!([row("a", "pending"), row("b", "never")]),
            json!([row(" ", "pending")]),
            vec![row("a", "pending"); MOST_TODOS + 1].into(),
        ] {
            events
                .todos(&object(json!({"entries": bad})))
                .await
                .unwrap();
        }
        drop(events);
        let Some(TurnEvent::Todos(rows)) = told.recv().await else {
            panic!("no plan");
        };
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0]["status"], "pending");
        assert!(!rows[0]["content"].as_str().unwrap().contains("secret"));
        assert!(told.recv().await.is_none());
    }

    #[tokio::test]
    async fn how_much_smaller_the_context_became_is_told() {
        let (mut events, mut told) = events();
        let event = json!({"before": 9, "after": 4, "of": "chat", "trimmed": 1, "failed": true});
        events.compacted(&object(event)).await.unwrap();
        events
            .compacted(&object(json!({"before": 9})))
            .await
            .unwrap();
        drop(events);
        let Some(TurnEvent::Compacted(kept)) = told.recv().await else {
            panic!("nothing told");
        };
        let expected = json!({"before": 9, "after": 4, "conversation": true, "failed": true});
        assert_eq!(Value::from(kept), expected);
        assert!(told.recv().await.is_none());
    }

    #[tokio::test]
    async fn steps_end_where_a_program_runs_away() {
        let (mut events, mut told) = events();
        events
            .thought(" The tables. ", Duration::from_millis(1260))
            .await
            .unwrap();
        events.thought("  ", Duration::ZERO).await.unwrap();
        events.bytes = MOST_BYTES;
        events.compacting().await.unwrap();
        events.bytes = 0;
        events.ticks = MOST_OF_A_KIND;
        let written = Written {
            doing: "thinking".to_owned(),
            tokens: 1234,
            rate: Some(20.4),
            took: Duration::ZERO,
        };
        events.progress(Some(written.clone()), 2).await.unwrap();
        (events.ticks, events.progress) = (0, None);
        events.progress(Some(written), 2).await.unwrap();
        drop(events);
        let mut seen = Vec::new();
        while let Some(TurnEvent::Step(step)) = told.recv().await {
            seen.push(Value::from(step));
        }
        let expected = [
            json!({"kind": "thought", "step_id": 1, "text": "The tables.", "seconds": 1.3}),
            json!({"kind": "progress", "label": "Thinking", "tokens": "1.2k", "rate": "20 tok/s", "step": 2}),
        ];
        assert_eq!(seen, expected);
    }

    #[tokio::test]
    async fn how_far_an_answer_is_is_told_a_few_times_a_second() {
        let (mut events, mut told) = events();
        let mut written = Written {
            doing: "thinking".to_owned(),
            tokens: 5,
            rate: None,
            took: Duration::ZERO,
        };
        events.progress(Some(written.clone()), 1).await.unwrap();
        written.tokens = 6;
        events.progress(Some(written.clone()), 1).await.unwrap();
        let before = Instant::now().checked_sub(PROGRESS);
        events.progress = before;
        written.tokens = 7;
        events.progress(Some(written), 1).await.unwrap();
        drop(events);
        let mut seen = Vec::new();
        while let Some(TurnEvent::Step(step)) = told.recv().await {
            seen.push(step["tokens"].clone());
        }
        assert_eq!(seen, ["5", "7"]);
    }

    #[test]
    fn a_rate_that_cannot_be_is_left_out() {
        assert_eq!(Value::from(stats(20.0, 0.4, None)), json!({"tps": 50.0}));
        for (tokens, seconds) in [(0.0, 0.0), (5.0, 0.0), (1e6, 0.1)] {
            assert!(stats(tokens, seconds, None).is_empty());
        }
        let event = object(json!({"used": 5, "window": 10}));
        let kept = stats(0.0, 0.0, Some((&event, true, 3)));
        let context = json!({"used": 5, "window": 10, "turns": 3, "estimated": true});
        assert_eq!(kept["context"], context);
    }
}
