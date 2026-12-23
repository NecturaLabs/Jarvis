//! The model calls of one request: the engine's and this server's own questions, one at a time, each
//! inside the model's turn. `webchat/engine_model.py` in Rust, with `site_complete` of
//! `webchat/taskcheck.py`.

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::{Duration, Instant},
};

use jarvis_contracts::{Json, TEXTS};
use jarvis_program::pyjson::dumps_letters;
use jarvis_tools_web::wire::Later;
use serde_json::{Value, json};
use tokio::sync::{Mutex as Place, mpsc::UnboundedSender, oneshot, watch};

use super::{
    filter::{Asks, NoAnswer},
    model::{Client, Failed, Piece, Question},
};
use crate::store::usage::Spent;

const SITE: Json = TEXTS.at("site_check");
const SITE_QUESTION: &str = SITE.at("question").words();
const SITE_TOOL: &str = SITE.at("tool").words();
/// The tool that answers whether a site is complete.
const COMPLETION: &str = "site_completion";
/// Calls of one request that wait. Each may be megabytes long.
const MOST_WAITING: usize = 8;
const CHARS_PER_TOKEN: usize = 4;
/// How long the model may take over a question of ours, once it is this request's turn.
const JUDGES: Duration = Duration::from_secs(20);
const CHECKS_A_SITE: Duration = Duration::from_secs(12);
const SITE_TOKENS: u64 = 96;

/// The model's turn, as the line of all requests gives it to this one (`runs/line.rs`).
pub trait Turns: Send + Sync {
    /// Asks for one.
    fn want(&self);
    /// Waits for the one that was asked for.
    fn turn(&self) -> Later<'_, ()>;
    /// Gives it back, or the place in the line for it.
    fn leaves(&self);
}

/// What came of a call, for the one that reads the engine's lines.
#[derive(Debug, PartialEq)]
pub enum Told {
    /// One of the engine's.
    Answered {
        id: String,
        said: Result<Value, Failed>,
        /// It was the user's own request, not a summary or a check beside it.
        is_the_reply: bool,
        took: Duration,
    },
    /// What a question of this server's own cost.
    Spent(Spent),
}

/// How the answer that is being written goes.
#[derive(Clone, Debug, PartialEq)]
pub struct Written {
    /// `thinking`, `reply` or the tool whose arguments are written.
    pub doing: String,
    pub tokens: usize,
    /// Tokens a second. None at the very beginning.
    pub rate: Option<f64>,
    pub took: Duration,
}

struct Writing {
    began: Instant,
    doing: String,
    chars: usize,
}

/// A call with this ID runs, or too many wait.
#[derive(Debug, PartialEq)]
pub struct Refused;

pub struct Calls {
    client: Arc<Client>,
    turns: Arc<dyn Turns>,
    told: UnboundedSender<Told>,
    /// One call at a time, first come first served.
    place: Place<()>,
    /// The engine's calls that run or wait. Dropping one stops it.
    open: Mutex<HashMap<String, oneshot::Sender<()>>>,
    writing: Mutex<Option<Writing>>,
    is_closed: watch::Sender<bool>,
}

/// The turn, given back however the call ends.
struct Turn<'a>(&'a dyn Turns);

impl Drop for Turn<'_> {
    fn drop(&mut self) {
        self.0.leaves();
    }
}

/// Nothing is written any more, also when the call was stopped.
struct Ends<'a>(&'a Mutex<Option<Writing>>);

impl Drop for Ends<'_> {
    fn drop(&mut self) {
        *lock(self.0) = None;
    }
}

fn lock<T>(of: &Mutex<T>) -> MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Calls {
    pub fn new(
        client: Arc<Client>,
        turns: Arc<dyn Turns>,
        told: UnboundedSender<Told>,
    ) -> Arc<Self> {
        Arc::new(Self {
            client,
            turns,
            told,
            place: Place::default(),
            open: Mutex::default(),
            writing: Mutex::default(),
            is_closed: watch::Sender::new(false),
        })
    }

    /// Does `work` in the model's turn.
    async fn within<T>(&self, work: impl Future<Output = T>) -> T {
        let _place = self.place.lock().await;
        let _turn = Turn(&*self.turns);
        self.turns.want();
        self.turns.turn().await;
        work.await
    }

    async fn closed(&self) {
        let mut closed = self.is_closed.subscribe();
        // An error would say that `self` is gone.
        let _ = closed.wait_for(|is_closed| *is_closed).await;
    }

    /// Puts a call of the engine in line. What comes of it is told.
    pub fn ask(self: &Arc<Self>, id: &str, body: Value, patience: Duration) -> Result<(), Refused> {
        let (stop, stopped) = oneshot::channel::<()>();
        let mut open = lock(&self.open);
        if open.len() > MOST_WAITING || open.contains_key(id) {
            return Err(Refused);
        }
        open.insert(id.to_owned(), stop);
        drop(open);
        let (calls, id) = (self.clone(), id.to_owned());
        tokio::spawn(async move {
            let question = Question::of_engine(body, patience);
            let mut took = Duration::ZERO;
            let said = tokio::select! {
                biased;
                () = calls.closed() => Err(Failed::Stopped),
                _ = stopped => Err(Failed::Stopped),
                said = calls.within(calls.answered(&question, &mut took)) => said,
            };
            lock(&calls.open).remove(&id);
            let _ = calls.told.send(Told::Answered {
                id,
                said,
                is_the_reply: question.is_the_reply,
                took,
            });
        });
        Ok(())
    }

    async fn answered(&self, question: &Question, took: &mut Duration) -> Result<Value, Failed> {
        let began = Instant::now();
        *lock(&self.writing) = question.is_the_reply.then(|| Writing {
            began,
            doing: "reply".to_owned(),
            chars: 0,
        });
        let _ends = Ends(&self.writing);
        let said = self
            .client
            .ask(question, &mut |piece| self.heard(piece))
            .await;
        *took = began.elapsed();
        said
    }

    fn heard(&self, Piece { doing, chars }: Piece<'_>) {
        if let Some(writing) = &mut *lock(&self.writing) {
            writing.chars += chars;
            if let Some(doing) = doing {
                doing.clone_into(&mut writing.doing);
            }
        }
    }

    /// How the reply goes, once something of it is written.
    #[expect(clippy::cast_precision_loss, reason = "no answer is that long")]
    pub fn written(&self) -> Option<Written> {
        let writing = lock(&self.writing);
        let writing = writing.as_ref().filter(|writing| writing.chars > 0)?;
        let took = writing.began.elapsed();
        let tokens = writing.chars / CHARS_PER_TOKEN;
        Some(Written {
            doing: writing.doing.clone(),
            tokens,
            rate: (took > Duration::from_secs(1)).then(|| tokens as f64 / took.as_secs_f64()),
            took,
        })
    }

    /// Stops a call the engine no longer needs. That is told as well.
    pub fn cancel(&self, id: &str) {
        lock(&self.open).remove(id);
    }

    /// Stops every call, and returns once nothing is asked of the model any more.
    pub async fn close(&self) {
        self.is_closed.send_replace(true);
        drop(self.place.lock().await);
    }

    /// Does `work` in one turn of the model, which may ask it several questions with `asked`. None: the
    /// request is over.
    pub async fn holding<T>(&self, work: impl Future<Output = T>) -> Option<T> {
        tokio::select! {
            biased;
            () = self.closed() => None,
            done = self.within(work) => Some(done),
        }
    }

    /// The answer to a question of this server's own, at the cost of the request.
    pub async fn asked(&self, question: &Question) -> Result<Value, Failed> {
        let said = self.client.ask(question, &mut |_| ()).await?;
        let _ = self.told.send(Told::Spent(Spent::read(&said["usage"])));
        Ok(said)
    }

    /// Asks a question of this server's own, at the cost of the request.
    async fn own(&self, question: &Question) -> Result<Value, NoAnswer> {
        let said = self.holding(self.asked(question)).await;
        said.ok_or(NoAnswer::Stopped)?.map_err(|_| NoAnswer::Failed)
    }

    /// Whether the reply to `words` leaves nothing of a requested site to do. This can keep a site
    /// from its users. It cannot allow one or choose where it goes.
    pub async fn is_site_complete(&self, words: &str, reply: &str) -> bool {
        let asked = dumps_letters(&json!({"task": words, "answer": reply}));
        let messages = json!([
            {"role": "system", "content": SITE_QUESTION},
            {"role": "user", "content": asked},
        ]);
        let tool = json!({
            "type": "function",
            "function": {
                "name": COMPLETION,
                "description": SITE_TOOL,
                "parameters": {
                    "type": "object",
                    "properties": {"complete": {"type": "boolean"}},
                    "required": ["complete"],
                    "additionalProperties": false,
                },
            },
        });
        let question = Question::of_ours(messages, tool, SITE_TOKENS, CHECKS_A_SITE);
        self.own(&question)
            .await
            .is_ok_and(|said| says_complete(&said))
    }
}

fn says_complete(said: &Value) -> bool {
    let has_words = !matches!(&said["content"], Value::Null) && said["content"] != "";
    let Some([call]) = said["tool_calls"].as_array().map(Vec::as_slice) else {
        return false;
    };
    let function = &call["function"];
    let given = function["arguments"].as_str();
    let given = given.and_then(|given| serde_json::from_str::<Value>(given).ok());
    !has_words
        && said["finish_reason"] == "tool_calls"
        && function["name"] == COMPLETION
        && given.is_some_and(|given| given["complete"] == true)
}

impl Asks for Calls {
    fn ask(&self, mut question: Value) -> Later<'_, Result<Value, NoAnswer>> {
        Box::pin(async move {
            let most = question["max_tokens"].as_u64().unwrap_or_default();
            let (messages, tool) = (question["messages"].take(), question["tool"].take());
            self.own(&Question::of_ours(messages, tool, most, JUDGES))
                .await
        })
    }
}

#[cfg(test)]
pub mod tests {
    use anyhow::Context as _;
    use tokio::{
        sync::{
            Semaphore,
            mpsc::{UnboundedReceiver, unbounded_channel},
        },
        time::timeout,
    };

    use super::{
        super::model::tests::{Does, Stand, cases, served},
        *,
    };

    /// The line of all requests, with a turn for one.
    pub struct Line {
        free: Semaphore,
        /// Whether this request wants a turn, and whether it has one.
        is_in: Mutex<(bool, bool)>,
        turns: Mutex<usize>,
    }

    impl Line {
        fn new(free: usize) -> Arc<Self> {
            Arc::new(Self {
                free: Semaphore::new(free),
                is_in: Mutex::default(),
                turns: Mutex::default(),
            })
        }
    }

    impl Turns for Line {
        fn want(&self) {
            let mut is_in = lock(&self.is_in);
            assert_eq!(*is_in, (false, false), "one call at a time");
            is_in.0 = true;
        }

        fn turn(&self) -> Later<'_, ()> {
            Box::pin(async {
                self.free.acquire().await.unwrap().forget();
                *lock(&self.is_in) = (false, true);
                *lock(&self.turns) += 1;
            })
        }

        fn leaves(&self) {
            let (_, has_turn) = std::mem::take(&mut *lock(&self.is_in));
            self.free.add_permits(usize::from(has_turn));
        }
    }

    const PATIENCE: Duration = Duration::from_secs(5);

    fn answer(words: &str) -> Does {
        let said = json!({
            "choices": [{"message": {"content": words}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        });
        Does::Says(200, said.to_string())
    }

    pub async fn calls(
        does: impl IntoIterator<Item = Does>,
        free: usize,
    ) -> (Arc<Calls>, UnboundedReceiver<Told>, Stand, Arc<Line>) {
        let stand = Stand::new(does, 1 << 20).await;
        let client = Arc::new(stand.client(served(&json!({})), false));
        let (line, (told, comes)) = (Line::new(free), unbounded_channel());
        (Calls::new(client, line.clone(), told), comes, stand, line)
    }

    fn body(words: &str) -> Value {
        json!({"messages": [{"role": "user", "content": words}]})
    }

    async fn next(comes: &mut UnboundedReceiver<Told>) -> (String, Result<Value, Failed>) {
        let told = timeout(PATIENCE, comes.recv()).await.unwrap();
        match told.unwrap() {
            Told::Answered { id, said, .. } => (id, said.map(|said| said["content"].clone())),
            Told::Spent(spent) => panic!("{spent:?}"),
        }
    }

    #[tokio::test]
    async fn each_call_has_a_turn_of_its_own_in_the_order_they_came() {
        let (calls, mut comes, stand, line) = calls(["1", "2", "3"].map(answer), 1).await;
        for id in ["a", "b", "c"] {
            calls.ask(id, body(id), PATIENCE).unwrap();
            tokio::task::yield_now().await;
        }
        for (id, said) in [("a", "1"), ("b", "2"), ("c", "3")] {
            assert_eq!(next(&mut comes).await, (id.to_owned(), Ok(said.into())));
        }
        let asked = stand.asked();
        let words = asked.iter().map(|asked| &asked["messages"][0]["content"]);
        assert_eq!(words.collect::<Vec<_>>(), ["a", "b", "c"]);
        assert_eq!((*lock(&line.turns), line.free.available_permits()), (3, 1));
    }

    #[tokio::test]
    async fn a_stopped_call_leaves_the_line_and_the_next_one_runs() {
        let (calls, mut comes, stand, line) = calls([answer("2")], 0).await;
        calls.ask("a", body("a"), PATIENCE).unwrap();
        tokio::task::yield_now().await;
        assert!(lock(&line.is_in).0);
        calls.cancel("a");
        assert_eq!(
            next(&mut comes).await,
            ("a".to_owned(), Err(Failed::Stopped))
        );
        assert_eq!(*lock(&line.is_in), (false, false));
        calls.ask("b", body("b"), PATIENCE).unwrap();
        line.free.add_permits(1);
        assert_eq!(next(&mut comes).await, ("b".to_owned(), Ok("2".into())));
        assert_eq!(stand.asked().len(), 1);
    }

    #[tokio::test]
    async fn nothing_is_asked_any_more_after_the_end() {
        let (calls, mut comes, stand, line) = calls([Does::Hangs(String::new())], 1).await;
        for id in ["a", "b"] {
            calls.ask(id, body(id), PATIENCE).unwrap();
            tokio::task::yield_now().await;
        }
        let asked = async {
            while stand.asked().is_empty() {
                tokio::task::yield_now().await;
            }
        };
        timeout(PATIENCE, asked).await.unwrap();
        timeout(PATIENCE, calls.close()).await.unwrap();
        assert_eq!(line.free.available_permits(), 1, "the turn is given back");
        for _ in 0..2 {
            assert_eq!(next(&mut comes).await.1, Err(Failed::Stopped));
        }
        let own = calls.is_site_complete("a site", "Done.").await;
        assert!(!own);
        calls.ask("c", body("c"), PATIENCE).unwrap();
        assert_eq!(next(&mut comes).await.1, Err(Failed::Stopped));
        assert_eq!(stand.asked().len(), 1);
    }

    #[tokio::test]
    async fn only_so_many_calls_wait_and_none_twice() {
        let (calls, _comes, _, _) = calls([], 0).await;
        calls.ask("0", body(""), PATIENCE).unwrap();
        assert_eq!(calls.ask("0", body(""), PATIENCE), Err(Refused));
        for id in 1..=MOST_WAITING {
            calls.ask(&id.to_string(), body(""), PATIENCE).unwrap();
        }
        assert_eq!(calls.ask("more", body(""), PATIENCE), Err(Refused));
    }

    #[tokio::test]
    async fn the_reply_tells_how_it_goes_while_it_is_written() {
        let begun = "data: {\"choices\":[{\"delta\":{\"tool_calls\":[{\"index\":0,\"function\":\
                     {\"name\":\"web_read\",\"arguments\":\"{}\"}}]}}]}\n";
        let (calls, _comes, _, _) = calls([Does::Hangs(begun.to_owned())], 1).await;
        assert_eq!(calls.written(), None);
        let mut asked = body("a");
        asked["stream"] = true.into();
        calls.ask("a", asked, PATIENCE).unwrap();
        let written = async {
            loop {
                if let Some(written) = calls.written() {
                    return written;
                }
                tokio::task::yield_now().await;
            }
        };
        let written = timeout(PATIENCE, written).await.unwrap();
        assert_eq!((written.doing.as_str(), written.tokens), ("web_read", 2));
        assert_eq!(written.rate, None);
        calls.close().await;
        assert_eq!(calls.written(), None);
    }

    #[tokio::test]
    async fn a_filter_asks_exactly_and_the_request_pays() {
        let (calls, mut comes, stand, _) =
            calls([answer("x"), Does::Says(500, "x".into())], 1).await;
        let asked = json!({
            "messages": [{"role": "user", "content": "herons"}],
            "tool": {"type": "function", "function": {"name": "verdict"}},
            "max_tokens": 64,
        });
        let said = calls.ask_judge(asked.clone()).await;
        assert_eq!(said.unwrap()["content"], "x");
        let sent = &stand.asked()[0];
        assert_eq!(sent["temperature"], 0.0);
        assert_eq!(sent["max_tokens"], 64);
        assert_eq!(sent["tool_choice"]["function"]["name"], "verdict");
        let spent = Spent::read(&json!({"prompt_tokens": 5, "completion_tokens": 2}));
        assert_eq!(comes.recv().await, Some(Told::Spent(spent)));
        assert_eq!(calls.ask_judge(asked).await, Err(NoAnswer::Failed));
    }

    impl Calls {
        async fn ask_judge(&self, question: Value) -> Result<Value, NoAnswer> {
            Asks::ask(self, question).await
        }
    }

    #[tokio::test]
    async fn a_site_is_complete_as_in_python() -> anyhow::Result<()> {
        for case in cases("site_checks")? {
            let mut message = case["said"].clone();
            let ends = message
                .as_object_mut()
                .context("a message")?
                .remove("finish_reason");
            let said = json!({"choices": [{"message": message, "finish_reason": ends}]});
            let (calls, _comes, stand, _) = calls([Does::Says(200, said.to_string())], 1).await;
            let [words, reply] = ["words", "reply"].map(|name| case[name].as_str().unwrap());
            let complete = calls.is_site_complete(words, reply).await;
            let sent = &stand.asked()[0];
            let tool = &sent["tool_choice"]["function"]["name"];
            let asked = json!([sent["messages"], sent["tools"], sent["max_tokens"], tool]);
            assert_eq!(
                json!({"asked": asked, "complete": complete}),
                case["comes"],
                "{case}"
            );
        }
        Ok(())
    }
}
