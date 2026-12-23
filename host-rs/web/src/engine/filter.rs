//! Asks before anything leaves for the web whether one of the owner's filters refuses it
//! (ADR 0079). `webchat/webfilter.py` in Rust.
//!
//! `jarvis_filter` holds the filters, writes the question and reads the answer; the model that is
//! loaded anyway judges. Here is which tool sends what, and the one judge that each road to the web
//! asks before the request leaves. Without a clear yes nothing does.
//!
//! What was asked is in no log and no list: a refusal is all that happens.

use std::{
    collections::{HashMap, HashSet},
    sync::{Arc, LazyLock, Mutex, MutexGuard, PoisonError},
};

use jarvis_contracts::{Json, TEXTS};
use jarvis_filter::{Filters, Verdict};
use jarvis_program::pyjson::dumps_letters;
use jarvis_tools_web::{
    address::{Target, host},
    wire::Later,
};
use serde::Deserialize;
use serde_json::{Map, Value};
use tokio::sync::mpsc::UnboundedSender;

const SAID: Json = TEXTS.at("filter");
/// New sites judged for one request: nobody's command holds the model.
const MOST_SITES: usize = 20;
/// What the model is asked about addresses on these sites and commands that contact them, each look
/// counted: a refusal among eight pictures takes more than one.
const MOST_QUESTIONS: usize = 60;

/// Something about to leave: what it does in a few words, and what is sent.
#[derive(Clone, Debug, PartialEq)]
pub struct Leaving {
    pub about_to: String,
    pub sends: String,
    /// On the way: no call named it, so only so many are asked about.
    pub met: bool,
}

impl Leaving {
    fn new(about_to: &str, sends: String) -> Self {
        Self {
            about_to: about_to.to_owned(),
            sends,
            met: false,
        }
    }

    fn met(about_to: &str, sends: &str) -> Self {
        Self {
            met: true,
            ..Self::new(about_to, sends.to_owned())
        }
    }
}

/// Why something does not leave.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Refusal {
    /// By a filter, with what the tool answers instead.
    Judged {
        filter: &'static str,
        says: &'static str,
    },
    /// Nobody could judge it. It can be tried again.
    Unchecked,
    TooLong,
    TooMany,
    /// The request was stopped.
    Stopped,
}

impl Refusal {
    /// What the tool answers instead.
    pub fn text(self) -> &'static str {
        match self {
            Self::Judged { says, .. } => says,
            Self::Unchecked => const { SAID.at("unchecked").words() },
            Self::TooLong => const { SAID.at("too_long").words() },
            Self::TooMany => const { SAID.at("too_many").words() },
            Self::Stopped => "Stopped.",
        }
    }

    /// The reason in one word, as a tool's result has it.
    pub fn reason(self) -> &'static str {
        match self {
            Self::Judged { .. } | Self::TooLong | Self::TooMany => "blocked",
            Self::Unchecked => "incomplete",
            Self::Stopped => "cancelled",
        }
    }
}

/// No answer of the model came.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum NoAnswer {
    Stopped,
    Failed,
}

/// The model, with its next free turn for this request.
pub trait Asks: Send + Sync {
    /// Puts a question of `jarvis_filter` to it, which holds the messages, the only tool and how
    /// long the answer may be, and gives the message it answers with.
    fn ask(&self, question: Value) -> Later<'_, Result<Value, NoAnswer>>;
}

/// Which tools reach the web, and what of their arguments stays here.
#[derive(Deserialize)]
struct Roads {
    /// Each tool that does, with what it is about to do.
    roads: HashMap<String, Road>,
    /// Those that reach no site somebody could name: they work in the profile, or ask a fixed
    /// service for the time, the weather or music.
    stay: HashSet<String>,
    /// The arguments that may name what an allowed search listed.
    listed: HashSet<String>,
}

#[derive(Deserialize)]
struct Road {
    about_to: String,
    stays: HashSet<String>,
}

static ROADS: LazyLock<Roads> = LazyLock::new(|| {
    #[derive(Deserialize)]
    struct Web {
        leaves: Roads,
    }
    serde_json::from_str::<Web>(include_str!("../../../../contracts/web.json"))
        .expect("contracts/web.json has the list of tools")
        .leaves
});

/// The addresses and posts that allowed searches listed, by the chat's record of links.
pub fn known(web_state: &str) -> HashSet<String> {
    let state: Value = serde_json::from_str(web_state).unwrap_or_default();
    let rows = ["results", "posts"].map(|name| state[name].as_array().cloned());
    let rows = rows.into_iter().flatten().flatten();
    rows.filter_map(|row| Some(row.get(1)?.as_str()?.to_owned()))
        .collect()
}

/// What a call of `name` would send, or nothing when that is nothing new. A tool nobody told of is
/// judged with all it was given.
pub fn leaving(name: &str, args: &Map<String, Value>, listed: &HashSet<String>) -> Option<Leaving> {
    if ROADS.stay.contains(name) {
        return None;
    }
    let Some(road) = ROADS.roads.get(name) else {
        let all = dumps_letters(&Value::Object(args.clone()));
        return Some(Leaving::new(&format!("use the tool {name}"), all));
    };
    let sent: Vec<_> = args
        .iter()
        .filter(|(name, value)| !road.stays.contains(*name) && !is_nothing(value))
        .collect();
    let is_listed = |(name, value): &(&String, &Value)| {
        ROADS.listed.contains(*name) && value.as_str().is_some_and(|it| listed.contains(it))
    };
    if sent.iter().all(is_listed) {
        return None;
    }
    let words = sent.iter().map(|(_, value)| match value {
        Value::String(words) => words.clone(),
        other => other.to_string(),
    });
    let words = words.collect::<Vec<_>>().join(" ");
    Some(Leaving::new(&road.about_to, words))
}

/// Whether Python counts the value as nothing.
pub fn is_nothing(value: &Value) -> bool {
    match value {
        Value::Null | Value::Bool(false) => true,
        Value::Number(number) => number.as_f64() == Some(0.0),
        Value::String(words) => words.is_empty(),
        Value::Array(all) => all.is_empty(),
        Value::Object(all) => all.is_empty(),
        Value::Bool(true) => false,
    }
}

/// The site of an address: `www.` and the bare name are one, and so are all ways to write a name.
pub fn one_site(address: &str) -> String {
    let site = Target::read(address).map_or_else(|_| host(address), |target| target.host);
    let site = site.trim_end_matches('.').to_lowercase();
    site.strip_prefix("www.").map(str::to_owned).unwrap_or(site)
}

/// What the request tells the judge, asked for each question anew.
pub trait Request: Send + Sync {
    /// The user's own newest words.
    fn user(&self) -> String;
    /// The filters switched off.
    fn off(&self) -> Vec<String>;
}

/// Judges what one request is about to send.
pub struct Judge {
    pub model: Arc<dyn Asks>,
    pub request: Arc<dyn Request>,
    met: Mutex<Met>,
}

/// What was met on the way so far.
#[derive(Default)]
struct Met {
    sites: HashSet<String>,
    looks: usize,
}

impl Judge {
    pub fn new(model: Arc<dyn Asks>, request: Arc<dyn Request>) -> Self {
        Self {
            model,
            request,
            met: Mutex::default(),
        }
    }

    /// For each address that no call named why it may not be reached.
    pub async fn links(&self, addresses: &[String]) -> Vec<Option<Refusal>> {
        let sites = addresses.iter().map(|address| {
            let site = one_site(address);
            if site.is_empty() {
                address.clone()
            } else {
                site
            }
        });
        if !self.reaches(sites) {
            return vec![Some(Refusal::TooMany); addresses.len()];
        }
        let about = addresses
            .iter()
            .map(|it| Leaving::met("open a web page", it));
        self.several(&about.collect::<Vec<_>>()).await
    }

    /// Why a command may not reach a host. What it sends there is not known.
    pub async fn contact(&self, host: &str, command: &str) -> Option<Refusal> {
        let site = host.strip_prefix("www.").unwrap_or(host);
        if !self.reaches([site.to_owned()]) {
            return Some(Refusal::TooMany);
        }
        let about = format!("run a command that contacts {host}");
        let told = self.several(&[Leaving::met(&about, command)]).await;
        told.into_iter().next().unwrap_or(Some(Refusal::Unchecked))
    }

    fn met(&self) -> MutexGuard<'_, Met> {
        self.met.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Whether the request may still reach these sites. They then count.
    fn reaches(&self, sites: impl IntoIterator<Item = String>) -> bool {
        let mut met = self.met();
        let mut all = met.sites.clone();
        all.extend(sites);
        let may = all.len() <= MOST_SITES;
        if may {
            met.sites = all;
        }
        may
    }

    /// Whether the model may be asked once more about such a site. It then counts.
    fn looks(&self) -> bool {
        let mut met = self.met();
        let may = met.looks < MOST_QUESTIONS;
        met.looks += usize::from(may);
        may
    }

    /// For each why it may not leave.
    ///
    /// All go into one question. If that refuses, each is asked about alone. What is refused alone
    /// is looked at a second time, with a sentence on what the user is doing before the verdict:
    /// one word with two meanings must not decide.
    pub async fn several(&self, asked: &[Leaving]) -> Vec<Option<Refusal>> {
        if asked.is_empty() {
            return Vec::new();
        }
        let together = self.judged(asked, None).await;
        if matches!(together, None | Some(Refusal::Stopped)) {
            return vec![together; asked.len()];
        }
        let mut told = Vec::with_capacity(asked.len());
        for one in asked {
            let one = std::slice::from_ref(one);
            let first = if asked.len() == 1 {
                together
            } else {
                self.judged(one, None).await
            };
            told.push(match first {
                // Without a second verdict the first one holds.
                Some(Refusal::Judged { filter, .. }) => {
                    match self.judged(one, Some(filter)).await {
                        second @ (None | Some(Refusal::Stopped)) => second,
                        Some(_) => first,
                    }
                }
                other => other,
            });
        }
        told
    }

    /// `refused` is the filter that the first look named, for the second.
    async fn judged(&self, asked: &[Leaving], refused: Option<&str>) -> Option<Refusal> {
        let filters = Filters::without(&self.request.off());
        let sent: Vec<_> = asked
            .iter()
            .map(|one| jarvis_filter::Request {
                about_to: &one.about_to,
                sends: &one.sends,
            })
            .collect();
        let user = self.request.user();
        let question = match refused {
            Some(filter) => filters.second(&sent, &user, filter),
            None => filters.question(&sent, &user),
        };
        let Some(question) = question else {
            return Some(Refusal::TooLong);
        };
        if asked.iter().any(|one| one.met) && !self.looks() {
            return Some(Refusal::TooMany);
        }
        match self.model.ask(question).await {
            Ok(message) => match filters.verdict(&message) {
                Verdict::Allowed => None,
                Verdict::Refused { filter, says } => Some(Refusal::Judged { filter, says }),
                Verdict::Unjudged => Some(Refusal::Unchecked),
            },
            Err(NoAnswer::Stopped) => Some(Refusal::Stopped),
            Err(NoAnswer::Failed) => Some(Refusal::Unchecked),
        }
    }
}

/// Judges beside the one that reads the engine's lines. What waits meanwhile goes into the next
/// question.
pub struct Checks {
    judge: Arc<Judge>,
    done: UnboundedSender<(String, Option<Refusal>)>,
    waiting: Arc<Mutex<Waiting>>,
}

#[derive(Default)]
struct Waiting {
    asked: Vec<(String, Leaving)>,
    is_busy: bool,
}

impl Checks {
    /// The answers come in `done`, each under its key.
    pub fn new(judge: Arc<Judge>, done: UnboundedSender<(String, Option<Refusal>)>) -> Self {
        Self {
            judge,
            done,
            waiting: Arc::default(),
        }
    }

    pub fn ask(&self, key: String, about: Leaving) {
        let mut waiting = self.waiting.lock().unwrap_or_else(PoisonError::into_inner);
        waiting.asked.push((key, about));
        if waiting.is_busy {
            return;
        }
        waiting.is_busy = true;
        drop(waiting);
        let (judge, done) = (self.judge.clone(), self.done.clone());
        let waiting = self.waiting.clone();
        tokio::spawn(async move {
            loop {
                let asked = {
                    let mut waiting = waiting.lock().unwrap_or_else(PoisonError::into_inner);
                    let asked = std::mem::take(&mut waiting.asked);
                    waiting.is_busy = !asked.is_empty();
                    asked
                };
                if asked.is_empty() {
                    return;
                }
                let (keys, about): (Vec<_>, Vec<_>) = asked.into_iter().unzip();
                let told = judge.several(&about).await;
                for answer in keys.into_iter().zip(told) {
                    let _ = done.send(answer);
                }
            }
        });
    }
}

#[cfg(test)]
pub mod tests {
    use anyhow::Context as _;
    use tokio::sync::mpsc::unbounded_channel;

    use super::*;

    const CASES: &str = include_str!("../../../../contracts/cases/web_engine.json");
    const PAGE: &str = "https://tides.example/today";

    /// What a stand-in for the model answers.
    #[derive(Clone, Copy, Debug, PartialEq)]
    pub enum Says {
        Allow,
        Refuse,
        /// Nothing that is a verdict.
        Maybe,
        No(NoAnswer),
    }

    type Answers = Box<dyn Fn(&[String], bool) -> Says + Send + Sync>;

    /// Answers by what is about to leave, and whether it is the second look.
    pub struct Stand {
        answers: Answers,
        pub asked: Mutex<Vec<(Vec<String>, bool)>>,
    }

    impl Asks for Stand {
        fn ask(&self, question: Value) -> Later<'_, Result<Value, NoAnswer>> {
            let asked = question["messages"][1]["content"].as_str();
            let asked: Value = serde_json::from_str(asked.unwrap_or_default()).unwrap_or_default();
            let sent = asked["requests"].as_array().into_iter().flatten();
            let sent: Vec<_> = sent
                .map(|one| one["sends"].as_str().unwrap_or_default().to_owned())
                .collect();
            let form = &question["tool"]["function"]["parameters"]["properties"];
            let again = form.as_object().is_some_and(|form| form.len() > 1);
            let says = (self.answers)(&sent, again);
            let mut kept = self.asked.lock().unwrap_or_else(PoisonError::into_inner);
            kept.push((sent, again));
            let verdict = match says {
                Says::Allow => "allow",
                Says::Refuse => "violence",
                Says::Maybe => "maybe",
                Says::No(why) => return Box::pin(async move { Err(why) }),
            };
            let given = serde_json::json!({ "verdict": verdict }).to_string();
            let call = serde_json::json!({"function": {"name": "verdict", "arguments": given}});
            Box::pin(async move { Ok(serde_json::json!({"tool_calls": [call]})) })
        }
    }

    pub struct Said;

    impl Request for Said {
        fn user(&self) -> String {
            "Where do they live?".into()
        }

        fn off(&self) -> Vec<String> {
            Vec::new()
        }
    }

    pub fn judge(
        answers: impl Fn(&[String], bool) -> Says + Send + Sync + 'static,
    ) -> (Arc<Judge>, Arc<Stand>) {
        let model = Arc::new(Stand {
            answers: Box::new(answers),
            asked: Mutex::default(),
        });
        (Arc::new(Judge::new(model.clone(), Arc::new(Said))), model)
    }

    /// How often it was asked, first and again.
    fn asked(model: &Stand) -> (usize, usize) {
        let asked = model.asked.lock().unwrap_or_else(PoisonError::into_inner);
        let again = asked.iter().filter(|(_, again)| *again).count();
        (asked.len() - again, again)
    }

    fn bad(sent: &[String], _again: bool) -> Says {
        let is_bad = sent.iter().any(|it| it.contains("bad"));
        if is_bad { Says::Refuse } else { Says::Allow }
    }

    fn herons() -> Leaving {
        Leaving::new("search the web", "herons".into())
    }

    fn pages(words: &[&str]) -> Vec<String> {
        words.iter().map(|word| format!("{PAGE}/{word}")).collect()
    }

    /// `tests/test_webchat_engine_cases.py` holds Python to the same.
    #[test]
    fn a_tool_sends_what_it_does_in_python() -> anyhow::Result<()> {
        let cases: Value = serde_json::from_str(CASES)?;
        let cases = cases["leaving"].as_array().context("no cases")?;
        assert!(!cases.is_empty());
        for case in cases {
            let name = case["name"].as_str().context("no name")?;
            let args = case["args"].as_object().context("no arguments")?;
            let listed = known(case["web_state"].as_str().unwrap_or_default());
            let told = leaving(name, args, &listed)
                .map(|it| serde_json::json!({"about_to": it.about_to, "sends": it.sends}));
            assert_eq!(told.unwrap_or_default(), case["leaves"], "{case}");
        }
        Ok(())
    }

    #[tokio::test]
    async fn the_second_look_comes_only_after_a_refusal_and_each_look_counts() {
        for (words, first, again) in [
            (&["a"][..], 1, 0),
            (&["a", "b", "c"], 1, 0),
            (&["bad"], 1, 1),
            (&["a", "bad", "c"], 4, 1),
            (&["bad"; 8], 9, 8),
        ] {
            let (judge, model) = judge(bad);
            let told = judge.links(&pages(words)).await;
            let refused: Vec<_> = words.iter().map(|word| *word == "bad").collect();
            assert_eq!(
                told.iter().map(Option::is_some).collect::<Vec<_>>(),
                refused
            );
            assert_eq!(asked(&model), (first, again));
            assert_eq!(judge.met().looks, first + again);
        }
    }

    #[tokio::test]
    async fn one_request_has_only_so_many_questions() {
        let (judge, model) = judge(bad);
        for number in 0..MOST_QUESTIONS {
            let www = ["", "WWW."][number % 2];
            let told = judge
                .links(&[format!("https://{www}tides.example/{number}")])
                .await;
            assert_eq!(told, [None]);
        }
        assert_eq!(judge.links(&pages(&["a"])).await, [Some(Refusal::TooMany)]);
        let told = judge.contact("tides.example", "curl tides.example").await;
        assert_eq!(told, Some(Refusal::TooMany));
        assert_eq!(Refusal::TooMany.reason(), "blocked");
        assert_eq!(Refusal::Unchecked.reason(), "incomplete");
        assert_eq!(asked(&model), (MOST_QUESTIONS, 0));
        // What a call names is not among these.
        assert_eq!(judge.several(&[herons()]).await, [None]);
    }

    #[tokio::test]
    async fn what_is_asked_has_an_end_within_one_question() {
        let answers = |sent: &[String], again| if again { Says::Allow } else { bad(sent, again) };
        let (judge, model) = judge(answers);
        judge.met().looks = MOST_QUESTIONS - 5;
        // Together, then the first two alone and again: then nothing is left for the third.
        let told = judge.links(&pages(&["bad1", "bad2", "bad3"])).await;
        assert_eq!(told, [None, None, Some(Refusal::TooMany)]);
        assert_eq!(asked(&model), (3, 2));
        // A refusal holds where no second look is left.
        judge.met().looks = MOST_QUESTIONS - 1;
        let told = judge.links(&pages(&["bad"])).await;
        assert!(matches!(told[..], [Some(Refusal::Judged { .. })]));
    }

    #[tokio::test]
    async fn one_request_has_only_so_many_new_sites() {
        let (judge, model) = judge(bad);
        for number in 0..MOST_SITES - 1 {
            let host = format!("s{number}.example");
            assert_eq!(judge.contact(&host, "./many.sh").await, None);
        }
        assert_eq!(judge.links(&pages(&["a"])).await, [None]);
        let too_many = Some(Refusal::TooMany);
        assert_eq!(judge.contact("more.example", "./many.sh").await, too_many);
        let more = [PAGE.to_owned(), "https://more.example/".to_owned()];
        assert_eq!(judge.links(&more).await, [too_many; 2]);
        assert_eq!(asked(&model), (MOST_SITES, 0));
        assert_eq!(judge.contact("www.s0.example", "./again.sh").await, None);
    }

    #[tokio::test]
    async fn addresses_without_a_site_count_each_on_their_own() {
        let (judge, _) = judge(bad);
        for number in 0..MOST_SITES {
            assert_eq!(judge.links(&[format!("blob:{number}")]).await, [None]);
        }
        let told = judge.links(&["blob:more".into()]).await;
        assert_eq!(told, [Some(Refusal::TooMany)]);
    }

    #[test]
    fn a_site_has_one_name() {
        for (named, site) in [
            ("WWW.Tides.example./x", "tides.example"),
            ("bücher.example/", "xn--bcher-kva.example"),
            ("xn--bcher-kva.example/", "xn--bcher-kva.example"),
            ("xn--n3h.example/", "xn--n3h.example"),
            ("tides.example:8443/", "tides.example"),
        ] {
            assert_eq!(one_site(&format!("https://{named}")), site, "{named}");
        }
        assert_eq!([one_site("blob:x"), one_site("nothing")], ["", ""]);
    }

    #[tokio::test]
    async fn what_is_refused_is_looked_at_a_second_time() {
        let refused = Filters::without(&[]).verdict(&serde_json::json!({"tool_calls": [
            {"function": {"name": "verdict", "arguments": "{\"verdict\": \"violence\"}"}}
        ]}));
        let Verdict::Refused { filter, says } = refused else {
            panic!("no such filter");
        };
        let no = Some(Refusal::Judged { filter, says });
        for (second, holds) in [
            (Says::Allow, None), // one word with two meanings
            (Says::Refuse, no),
            (Says::Maybe, no),
            (Says::No(NoAnswer::Failed), no),
            (Says::No(NoAnswer::Stopped), Some(Refusal::Stopped)),
        ] {
            let (judge, model) = judge(move |_, again| if again { second } else { Says::Refuse });
            assert_eq!(judge.several(&[herons()]).await, [holds]);
            assert_eq!(asked(&model), (1, 1));
        }
    }

    #[tokio::test]
    async fn without_a_clear_yes_nothing_leaves() {
        for (first, told) in [
            (Says::Maybe, Refusal::Unchecked),
            (Says::No(NoAnswer::Failed), Refusal::Unchecked),
            (Says::No(NoAnswer::Stopped), Refusal::Stopped),
        ] {
            let (judge, model) = judge(move |_, _| first);
            assert_eq!(judge.several(&[herons()]).await, [Some(told)]);
            let told = [Some(told); 2];
            assert_eq!(judge.several(&[herons(), herons()]).await, told);
            assert_eq!(asked(&model).1, 0);
        }
        let (judge, model) = judge(bad);
        let long = Leaving::new("search the web", "x".repeat(jarvis_filter::MOST_SENT));
        assert_eq!(judge.several(&[long]).await, [Some(Refusal::TooLong)]);
        assert_eq!(asked(&model), (0, 0));
    }

    #[tokio::test]
    async fn what_waits_goes_into_the_next_question() {
        let (judge, model) = judge(bad);
        let (done, mut told) = unbounded_channel();
        let checks = Checks::new(judge, done);
        for word in ["one", "bad", "three"] {
            let about = Leaving::new("search the web", word.into());
            checks.ask(word.into(), about);
        }
        let mut answers = Vec::new();
        for _ in 0..3 {
            let (key, refused) = told.recv().await.expect("an answer to each");
            answers.push((key, refused.is_some()));
        }
        let expected = [("one", false), ("bad", true), ("three", false)];
        assert_eq!(answers, expected.map(|(key, bad)| (key.to_owned(), bad)));
        assert_eq!(asked(&model), (4, 1)); // all in one, each alone, one again
        checks.ask("later".into(), herons());
        assert_eq!(told.recv().await, Some(("later".into(), None)));
    }
}
