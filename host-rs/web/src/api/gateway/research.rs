//! What a computer looks up on the web.
//!
//! Whoever may ask, what they ask and whether it may leave is decided here. The look-up itself is done
//! by `jarvis-reader` (`reader`), over a talk of its own (`link::Talk`). It asks back before a page
//! leads it to another site.

use std::{
    collections::{HashMap, HashSet},
    path::{Path, PathBuf},
    sync::{Arc, LazyLock},
    time::Duration,
};

use anyhow::Context as _;
use http::StatusCode;
use jarvis_accounts::{site::chosen, usage::Spent};
use jarvis_contracts::{Json, LIMITS, TEXTS, WEB};
use jarvis_model::server::Trouble;
use jarvis_outgoing::{Known, search_refusal};
use jarvis_program::{
    log::{Event, Level},
    request,
};
use jarvis_tools_web::wire::Later;
use regex_lite::Regex;
use serde::Deserialize;
use serde_json::{Map, Value, json};
use tokio::{
    runtime::Handle,
    sync::Semaphore,
    task::{JoinHandle, spawn_blocking},
    time::{error::Elapsed, timeout},
};

use jarvis_reader::{self as reader, Reader};

use super::{calls::guessed_tokens, recent::Recent};
use crate::{
    api::{Answer, Api, Halt, Said, places::Kind},
    door::Wanted,
    engine::{
        filter::{Asks, Judge, NoAnswer, Refusal, Request, leaving},
        model::{Client, Question, Served},
    },
    link::{self, Talk},
    runs,
    store::{hex, random},
    words::strip,
};

const ALL: Json = WEB.at("lookups");
const LIMIT: Json = LIMITS.at("look_up");
const SAID: Json = TEXTS.at("look_up");
/// What is said of a look-up that failed for a reason that is not the computer's to know.
const FAILED: &str = TEXTS.at("web_failure").at("lookup").words();
pub const LARGEST_BODY: usize = LIMIT.at("bytes").whole();
/// How long the reader may take over a look-up without a word.
const ANSWER: Duration = Duration::from_secs(LIMIT.at("answer_s").whole() as u64);
/// How long it waits to hear whether a page may send it on. A turn of the model can be far.
const REACHES: Duration = Duration::from_secs(LIMIT.at("reaches_s").whole() as u64);

/// What a look-up may be given.
#[derive(Deserialize)]
struct LookUp {
    path: String,
    properties: HashMap<String, Field>,
    required: Vec<String>,
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "lowercase")]
enum Field {
    String {
        #[serde(default, rename = "minLength")]
        least: usize,
        #[serde(rename = "maxLength")]
        most: usize,
        #[serde(default)]
        pattern: Option<String>,
    },
    Integer {
        minimum: i64,
        maximum: i64,
    },
}

static LOOK_UPS: LazyLock<HashMap<String, LookUp>> = LazyLock::new(|| {
    #[derive(Deserialize)]
    struct Web {
        lookups: HashMap<String, LookUp>,
    }
    serde_json::from_str::<Web>(include_str!("../../../../../contracts/web.json"))
        .expect("contracts/web.json has the look-ups")
        .lookups
});

/// The look-up that `path` asks for.
fn named(path: &str) -> Option<(&'static str, &'static LookUp)> {
    let mut all = LOOK_UPS.iter();
    let (name, look_up) = all.find(|(_, look_up)| look_up.path == path)?;
    Some((name, look_up))
}

pub fn is_look_up(path: &str) -> bool {
    const PATHS: [&str; 4] = [
        ALL.at("web_search").at("path").words(),
        ALL.at("web_read").at("path").words(),
        ALL.at("reddit_search").at("path").words(),
        ALL.at("reddit_read").at("path").words(),
    ];
    PATHS.contains(&path)
}

impl LookUp {
    /// The arguments cleaned as `validate_args` in `jarvis/operations.py` does it, in the order they came.
    fn read(&self, given: Map<String, Value>) -> Option<Map<String, Value>> {
        let checked = given.into_iter().map(|(name, value)| {
            let value = self.properties.get(&name)?.read(&value)?;
            Some((name, value))
        });
        let args: Map<_, _> = checked.collect::<Option<_>>()?;
        let mut required = self.required.iter();
        required.all(|name| args.contains_key(name)).then_some(args)
    }
}

impl Field {
    fn read(&self, value: &Value) -> Option<Value> {
        match self {
            Self::String {
                least,
                most,
                pattern,
            } => {
                let text = strip(value.as_str()?);
                let fits = (*least..=*most).contains(&text.chars().count());
                let is_like = pattern.as_ref().is_none_or(|pattern| {
                    let pattern = Regex::new(&format!(r"\A(?:{pattern})\z"));
                    pattern.is_ok_and(|pattern| pattern.is_match(text))
                });
                (fits && is_like).then(|| text.into())
            }
            Self::Integer { minimum, maximum } => {
                let number = whole(value)?;
                (*minimum..=*maximum)
                    .contains(&number)
                    .then(|| number.into())
            }
        }
    }
}

/// A whole number, also one written as `3.0`.
#[expect(
    clippy::cast_possible_truncation,
    reason = "one past the range is at its end, which no look-up takes"
)]
fn whole(value: &Value) -> Option<i64> {
    let written = || value.as_f64().filter(|number| number.fract() == 0.0);
    value.as_i64().or_else(|| Some(written()? as i64))
}

/// What a body asks for, and whether people in a call ask: anything but a plain false says so
/// (ADR 0078).
fn read(look_up: &LookUp, body: &[u8]) -> Option<(Map<String, Value>, bool)> {
    let mut given: Map<String, Value> = serde_json::from_slice(body).ok()?;
    let callers = given.shift_remove("callers");
    let args = look_up.read(given)?;
    Some((args, callers.is_some_and(|callers| callers != false)))
}

/// What a search sends to the public engines.
fn searched(name: &str, args: &Map<String, Value>) -> Option<String> {
    let words = |name: &str| args.get(name).and_then(Value::as_str).unwrap_or_default();
    match name {
        "web_search" => Some(words("query").to_owned()),
        "reddit_search" => {
            let subreddit = words("subreddit");
            let subreddit = subreddit.strip_prefix("r/").unwrap_or(subreddit);
            Some(format!("{} {subreddit}", words("query")))
        }
        _ => None,
    }
}

fn refused(status: StatusCode, words: &str) -> Said {
    Said::json(status, &json!({"error": {"message": words}}))
}

/// What is said to a body that asks for no look-up, or does not come.
pub fn invalid() -> Said {
    let words = const { SAID.at("invalid").words() };
    refused(StatusCode::BAD_REQUEST, words)
}

/// A look-up that gave nothing, and why.
fn nothing(words: &str) -> Said {
    Said::json(StatusCode::OK, &json!({"ok": false, "text": words}))
}

/// What the owner set.
#[derive(Deserialize)]
pub struct Told {
    /// The look-ups that no computer gets.
    denied: HashSet<String>,
    /// The file with the filters that are switched on and off.
    filters: PathBuf,
    reader: reader::Told,
}

pub struct LookUps {
    denied: HashSet<String>,
    filters: PathBuf,
    reader: Reader,
    /// Of all accounts together.
    places: Semaphore,
    pub recent: Recent,
}

impl LookUps {
    pub fn new(set: Told) -> Self {
        Self {
            denied: set.denied,
            filters: set.filters,
            reader: Reader::new(set.reader),
            places: Semaphore::new(const { LIMIT.at("at_once").whole() }),
            recent: Recent::default(),
        }
    }
}

/// The filters that are off by what the owner chose in `file`. It is read each time, so that a switch
/// holds from the next look-up on.
pub fn switched_off(file: &Path) -> Vec<String> {
    jarvis_filter::off(&chosen(file))
}

/// What the judge hears of the request a look-up is part of.
struct Heard {
    words: String,
    filters: PathBuf,
}

impl Request for Heard {
    fn user(&self) -> String {
        self.words.clone()
    }

    fn off(&self) -> Vec<String> {
        switched_off(&self.filters)
    }
}

/// The model for the questions of one look-up. Each waits in the one line for all.
struct Line {
    api: Arc<Api>,
    account: String,
}

impl Line {
    async fn answer(&self, question: Value) -> anyhow::Result<Value> {
        let model = &self.api.model;
        // Look-ups of an account come side by side.
        let place = format!("{}:filter:{}", self.account, hex(&random::<16>()?));
        let asked = runs::Asked {
            profile: place,
            ..runs::Asked::default()
        };
        let ticket = self.api.life.line.admit(asked, false).await;
        let ticket = ticket.map_err(|why| anyhow::anyhow!("{why:?}"))?;
        let seated = ticket.seat(|_| ()).await;
        seated.map_err(|why| anyhow::anyhow!("{why:?}"))?;
        // Asked once it has the turn, which may have been a while: it is of the model as it is now.
        let said = self.api.link.ask(link::Question::Model { effort: None });
        let mut said: Value = serde_json::from_slice(&said.await.context("no model")?)?;
        let served = Served {
            name: serde_json::from_value(said["model"].take())?,
            temperature: None,
            thinking_temperature: None,
            logit_bias: serde_json::from_value(said["bias"].take())?,
            efforts: HashMap::new(),
            patience_s: model.patience().as_secs_f64(),
            is_remote: model.is_remote(),
        };
        // One that is off has nobody wait, and the turn is free for others.
        let is_off = |why: &Trouble| *why == Trouble::Unreached;
        let client = Client::new(Arc::clone(model), served, Box::new(is_off));
        let size = Spent {
            prompt: guessed_tokens(&question.to_string()),
            completion: 0,
            cached: 0,
        };
        let question = Question::of_the_filter(question).pinned();
        let mut owed = Owed {
            api: Arc::clone(&self.api),
            account: self.account.clone(),
            client: &client,
            spent: Some(size),
        };
        let answer = client.ask(&question, &mut |_| ()).await;
        drop(ticket);
        if let Ok(answer) = &answer
            && answer["usage"].is_object()
        {
            owed.spent = Some(Spent::read(&answer["usage"]));
        }
        if let Some(counted) = owed.count() {
            let _ = counted.await; // before the look-up has its answer
        }
        answer.map_err(|why| anyhow::anyhow!("{why:?}"))
    }
}

/// What a question of the filters costs its account. Without an answer that says so, also for whoever
/// leaves before it, that is the size of the question, when the model may have worked on it.
struct Owed<'a> {
    api: Arc<Api>,
    account: String,
    client: &'a Client,
    spent: Option<Spent>,
}

impl Owed<'_> {
    fn count(&mut self) -> Option<JoinHandle<()>> {
        let spent = self.spent.take().filter(|_| self.client.has_worked())?;
        let (api, account) = (Arc::clone(&self.api), self.account.clone());
        let count = move || {
            if api.usage.record(&account, spent, "", "cli").is_err() {
                Event::new(Level::Error, "web.refused", "A question was not counted")
                    .code("account", &account)
                    .code("reason", "unrecorded")
                    .write();
            }
        };
        // None is there any more when the server ends.
        Handle::try_current()
            .ok()
            .map(|here| here.spawn_blocking(count))
    }
}

impl Drop for Owed<'_> {
    fn drop(&mut self) {
        self.count();
    }
}

impl Asks for Line {
    fn ask(&self, question: Value) -> Later<'_, Result<Value, NoAnswer>> {
        Box::pin(async move { self.answer(question).await.map_err(|_| NoAnswer::Failed) })
    }
}

/// Whose look-up it is.
struct Asker<'a> {
    bearer: &'a str,
    request: &'a str,
    account: &'a str,
    computer: &'a str,
}

impl Api {
    /// Looks something up for a computer. When this is dropped, the computer is gone, and the look-up
    /// ends. With the account.
    pub(in crate::api) async fn look_up(
        self: &Arc<Self>,
        wanted: &Wanted,
        body: &[u8],
        request: &str,
    ) -> (Answer, String) {
        let (Some(call), Some((name, look_up))) = (&wanted.call, named(&wanted.path)) else {
            return (Err(Halt::misplaced()), String::new());
        };
        let caller = match self.admitted(&call.bearer, request).await {
            Ok(Ok((caller, _))) => caller,
            Ok(Err((said, account))) => return (Ok(said), account),
            Err(halt) => return (Err(halt), String::new()),
        };
        let asker = Asker {
            bearer: &call.bearer,
            request,
            account: &caller.computer.profile,
            computer: &caller.computer.id,
        };
        let looks = request::within(request, self.looked_up(&asker, name, look_up, body));
        let answer = tokio::select! {
            answer = looks => answer,
            () = self.signed_out(&caller.computer) => match self.still_known(&call.bearer, request).await {
                Ok(Err((said, _))) => Ok(said),
                Ok(Ok(_)) => Err(anyhow::anyhow!("signed out and in again").into()),
                Err(halt) => Err(halt),
            },
        };
        (answer, caller.computer.profile)
    }

    async fn looked_up(
        self: &Arc<Self>,
        asker: &Asker<'_>,
        name: &str,
        look_up: &LookUp,
        body: &[u8],
    ) -> Answer {
        let set = &self.look_ups;
        if set.denied.contains(name) {
            let words = const { SAID.at("disabled").words() };
            return Ok(refused(StatusCode::FORBIDDEN, words));
        }
        let busy = || {
            let words = const { SAID.at("busy").words() };
            Ok(refused(StatusCode::SERVICE_UNAVAILABLE, words))
        };
        let Ok(_place) = set.places.try_acquire() else {
            return busy();
        };
        let Some(_own) = self.places.take(asker.account, Kind::LookUp) else {
            return busy();
        };
        let Some((args, for_callers)) = read(look_up, body) else {
            return Ok(invalid());
        };
        let judge = self.judge_of(asker, for_callers).await?;
        if let Some((judge, listed)) = &judge
            && let Some(about) = leaving(name, &args, listed)
        {
            let told = judge.several(&[about]).await;
            if let Some(why) = told.into_iter().next().unwrap_or(Some(Refusal::Unchecked)) {
                return Ok(nothing(why.text()));
            }
        }
        // Whatever was read before may be in it: the client says nothing of that.
        let known = Known {
            outside: true,
            ..Known::default()
        };
        if searched(name, &args).is_some_and(|query| search_refusal(&query, &known).is_some()) {
            return Ok(nothing(FAILED));
        }
        // The judge can take minutes. For whoever was signed out meanwhile nothing leaves.
        match self.still_known(asker.bearer, asker.request).await? {
            Ok(same) if same == asker.account => {}
            Ok(_) => return Err(anyhow::anyhow!("another account").into()),
            Err((said, _)) => return Ok(said),
        }
        let question = reader::Question::LookUp {
            request: asker.request,
            profile: asker.account,
            name,
            args: &args,
            judged: judge.is_some(),
        };
        let judge = judge.as_ref().map(|(judge, _)| judge);
        // It may have asked somebody, so nobody else may take it up.
        let asked = asked_of(&set.reader, &question, judge).await;
        let (mut said, text) = asked.unwrap_or_default();
        if let Some(status) = said["status"].as_u64() {
            let status = u16::try_from(status).ok();
            let status = status.and_then(|status| StatusCode::from_u16(status).ok());
            let words = said["why"].as_str().unwrap_or_default();
            return Ok(refused(
                status.unwrap_or(StatusCode::SERVICE_UNAVAILABLE),
                words,
            ));
        }
        let Some(ok) = said["ok"].as_bool() else {
            return Ok(nothing(FAILED));
        };
        let listed: Vec<String> = serde_json::from_value(said["listed"].take()).unwrap_or_default();
        if judge.is_some() && !listed.is_empty() {
            set.recent.lists(asker.computer, listed);
        }
        let mut answer = json!({"ok": ok, "text": text});
        if let Some(reason) = said["reason"].as_str() {
            answer["reason"] = reason.into();
        }
        Ok(Said::json(StatusCode::OK, &answer))
    }

    /// What judges a look-up, with what the computer's searches listed. Nobody judges the owner's own.
    async fn judge_of(
        self: &Arc<Self>,
        asker: &Asker<'_>,
        for_callers: bool,
    ) -> Result<Option<(Judge, HashSet<String>)>, Halt> {
        let (api, account) = (Arc::clone(self), asker.account.to_owned());
        let is_owner = spawn_blocking(move || api.access.is_owner(&account)).await;
        if is_owner?? && !for_callers {
            return Ok(None);
        }
        let (words, listed) = self.look_ups.recent.of(asker.computer);
        let line = Line {
            api: Arc::clone(self),
            account: asker.account.to_owned(),
        };
        let heard = Heard {
            words,
            filters: self.look_ups.filters.clone(),
        };
        let judge = Judge::new(Arc::new(line), Arc::new(heard));
        Ok(Some((judge, listed)))
    }
}

/// Has the reader look something up. One that says nothing any more gets no further question.
async fn asked_of(
    reader: &Reader,
    question: &reader::Question<'_>,
    judge: Option<&Judge>,
) -> anyhow::Result<(Value, String)> {
    let (talk, used) = timeout(ANSWER, reader.ask(question)).await??;
    let found = found(talk, judge).await;
    if let Err(why) = &found
        && why.is::<Elapsed>()
    {
        reader.leave(&used);
    }
    found
}

/// What the reader found, with its text. It hears where a page may lead it.
async fn found(mut talk: Talk, judge: Option<&Judge>) -> anyhow::Result<(Value, String)> {
    let mut next = None;
    loop {
        let (said, text) = match next.take() {
            Some(answer) => answer,
            None => timeout(ANSWER, talk.answer()).await??,
        };
        let Some(addresses) = said.get("reaches") else {
            return Ok((said, String::from_utf8_lossy(&text).into_owned()));
        };
        let addresses: Vec<String> = serde_json::from_value(addresses.clone())?;
        // Without a judge it asks nothing. Then nobody can say yes.
        let unchecked = || vec![Some(Refusal::Unchecked); addresses.len()];
        let judged = async {
            match judge {
                Some(judge) => timeout(REACHES, judge.links(&addresses)).await,
                None => Ok(unchecked()),
            }
        };
        let why = tokio::select! {
            why = judged => why.unwrap_or_else(|_| unchecked()),
            // It has its page, and does not need what a part of that page asked for.
            answer = talk.answer() => {
                next = Some(answer?);
                continue;
            }
        };
        let why: Vec<_> = why
            .iter()
            .map(|why| why.map_or("", Refusal::text))
            .collect();
        talk.say(json!({ "why": why }), &[]).await?;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::engine::filter::tests::{Says, judge};

    fn reader(script: &str) -> Reader {
        let told = json!({"command": ["/bin/sh", "-c", script], "environment": {}, "first": {}});
        Reader::new(serde_json::from_value(told).unwrap())
    }

    fn question(args: &Map<String, Value>) -> reader::Question<'_> {
        reader::Question::LookUp {
            request: "1",
            profile: "2",
            name: "web_read",
            args,
            judged: true,
        }
    }

    fn read_as(name: &str, body: &str) -> Option<(Value, bool)> {
        let (args, callers) = read(&LOOK_UPS[name], body.as_bytes())?;
        Some((args.into(), callers))
    }

    #[test]
    fn each_look_up_has_its_address() {
        for (name, look_up) in LOOK_UPS.iter() {
            assert!(is_look_up(&look_up.path), "{name}");
            assert_eq!(named(&look_up.path).unwrap().0, name);
        }
        assert!(!is_look_up("/gateway/v1/web") && named("/gateway/v1/web/searches").is_none());
    }

    #[test]
    fn a_body_is_taken_only_with_what_its_look_up_may_be_given() {
        let long = |letters: usize| format!(r#"{{"query":"{}"}}"#, "é".repeat(letters));
        for (name, body, args) in [
            (
                "web_search",
                r#"{"count":3.0,"query":"\u001c herons "}"#,
                json!({"count": 3, "query": "herons"}),
            ),
            (
                "reddit_search",
                r#"{"query":"a","subreddit":"r/Coffee"}"#,
                json!({"query": "a", "subreddit": "r/Coffee"}),
            ),
            (
                "reddit_read",
                r#"{"post_id":"aBc12"}"#,
                json!({"post_id": "aBc12"}),
            ),
            ("web_read", r#"{"url":"x"}"#, json!({"url": "x"})),
            ("web_search", &long(200), json!({"query": "é".repeat(200)})),
        ] {
            assert_eq!(read_as(name, body), Some((args, false)), "{body}");
        }
        for (name, body) in [
            ("web_search", "{}"),
            ("web_search", "[]"),
            ("web_search", ""),
            ("web_search", r#"{"query":" "}"#),
            ("web_search", r#"{"query":7}"#),
            ("web_search", r#"{"query":"\ud83d"}"#),
            ("web_search", r#"{"query":"a","count":0}"#),
            ("web_search", r#"{"query":"a","count":9}"#),
            ("web_search", r#"{"query":"a","count":1.5}"#),
            ("web_search", r#"{"query":"a","count":1e300}"#),
            ("web_search", r#"{"query":"a","count":true}"#),
            ("web_search", r#"{"query":"a","count":null}"#),
            ("web_search", r#"{"query":"a","read":1}"#),
            ("web_search", &long(201)),
            ("web_read", r#"{"result":1}"#),
            ("web_read", r#"{"url":"x","find":""}"#),
            ("reddit_search", r#"{"query":"a","subreddit":"../bad"}"#),
            ("reddit_search", r#"{"query":"a","subreddit":"a b"}"#),
            ("reddit_read", r#"{"post_id":"../abc"}"#),
            ("reddit_read", r#"{"post_id":""}"#),
        ] {
            assert_eq!(read_as(name, body), None, "{name} {body}");
        }
    }

    #[test]
    fn whoever_does_not_plainly_deny_it_asks_for_people_in_a_call() {
        for (callers, for_them) in [
            ("false", false),
            ("true", true),
            ("null", true),
            ("0", true),
            (r#""""#, true),
            ("[]", true),
        ] {
            let body = format!(r#"{{"callers":{callers},"query":"a"}}"#);
            let read = read_as("web_search", &body);
            assert_eq!(read, Some((json!({"query": "a"}), for_them)), "{callers}");
        }
    }

    #[test]
    fn what_a_search_sends_has_its_subreddit() {
        let of = |args: Value| args.as_object().unwrap().clone();
        let args = of(json!({"query": "beans", "subreddit": "r/Coffee"}));
        assert_eq!(searched("reddit_search", &args).unwrap(), "beans Coffee");
        assert_eq!(searched("web_search", &args).unwrap(), "beans");
        assert_eq!(searched("web_read", &of(json!({"url": "x"}))), None);
    }

    #[tokio::test]
    async fn the_reader_hears_of_each_address_whether_it_may_go_there() {
        let (judge, _) = judge(|sent, _| {
            if sent.iter().any(|sent| sent.contains("bad")) {
                Says::Refuse
            } else {
                Says::Allow
            }
        });
        for judge in [Some(&*judge), None] {
            let (ours, mut reader) = Talk::pair().unwrap();
            let reads = async {
                let addresses = ["https://gulls.example/", "https://bad.example/"];
                let asked = json!({ "reaches": addresses });
                reader.say(asked, &[]).await.unwrap();
                let (told, _) = reader.answer().await.unwrap();
                let text = "High water é \u{1f30a}".as_bytes();
                reader.say(json!({"ok": true}), text).await.unwrap();
                told
            };
            let (said, told) = tokio::join!(found(ours, judge), reads);
            assert_eq!(said.unwrap().1, "High water é \u{1f30a}");
            let why = told["why"].as_array().unwrap();
            assert_eq!(why.len(), 2);
            assert_eq!(why[0] == "", judge.is_some());
            assert_ne!(why[1], "");
        }
    }

    #[tokio::test]
    async fn an_answer_does_not_wait_for_the_question_before_it() {
        struct Never;
        impl Asks for Never {
            fn ask(&self, _: Value) -> Later<'_, Result<Value, NoAnswer>> {
                Box::pin(std::future::pending())
            }
        }
        let heard = Heard {
            words: String::new(),
            filters: PathBuf::new(),
        };
        let judge = Judge::new(Arc::new(Never), Arc::new(heard));
        let (ours, mut reader) = Talk::pair().unwrap();
        let reads = async {
            let asked = json!({"reaches": ["https://gulls.example/"]});
            reader.say(asked, &[]).await.unwrap();
            reader.say(json!({"ok": true}), b"Tides").await.unwrap();
        };
        let (said, ()) = tokio::join!(found(ours, Some(&judge)), reads);
        assert_eq!(
            said.unwrap(),
            (json!({"ok": true, "bytes": 5}), "Tides".into())
        );
    }

    #[tokio::test]
    async fn a_reader_that_hangs_is_replaced_and_one_that_only_fails_is_not() {
        // The one hears its first packet and says nothing. The other hangs up on each question.
        let drops = "exec python3 -Ic 'import socket\nlink = socket.socket(fileno=0)\n\
                     while link.recv(65536): pass'";
        for (script, is_replaced) in [("exec sleep 30 >/dev/null", true), (drops, false)] {
            let reader = self::reader(script);
            let args = Map::new();
            let question = question(&args);
            let (_talk, first) = reader.ask(&question).await.unwrap();
            if is_replaced {
                tokio::time::pause(); // and goes on by itself while everybody waits
            }
            assert!(asked_of(&reader, &question, None).await.is_err());
            if is_replaced {
                tokio::time::resume();
            }
            let (_talk, next) = reader.ask(&question).await.unwrap();
            assert_eq!(!first.is_same(&next), is_replaced);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_reader_that_says_nothing_or_leaves_is_given_up() {
        let (ours, reader) = Talk::pair().unwrap();
        assert!(found(ours, None).await.is_err());
        drop(reader);
        let (ours, reader) = Talk::pair().unwrap();
        drop(reader);
        assert!(found(ours, None).await.is_err());
    }
}
