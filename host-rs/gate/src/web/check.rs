//! The check of what the user's words allow: the model is asked once, and its answer is bound to words the
//! user really wrote.
//!
//! [`Check`] asks nothing and waits for nothing itself. Its caller does each [`Step`] and tells it how
//! that went, with the time and the user's words as they are [`Now`].

use std::sync::LazyLock;

use fancy_regex::Regex;
use jarvis_program::pyjson;
use serde::Deserialize;
use serde_json::{Map, Value, json};

use super::{
    READ, Task, UNFINISHED,
    allow::{WHOLE, Work, is_something},
    words,
};
use crate::{
    facts::{FACTS, lists},
    listing::lines,
    shown::sha256,
};

pub fn is_space(c: char) -> bool {
    jarvis_grounding::is_space(jarvis_grounding::Side::Host, c)
}

/// A message of the chat.
#[derive(Clone, Debug, Deserialize)]
pub struct Message {
    pub role: String,
    pub content: String,
    #[serde(default)]
    pub stopped: bool,
    /// Whether the reply did something.
    #[serde(default)]
    pub acted: bool,
}

/// How things stand when the check is told something.
#[derive(Clone, Copy, Debug)]
pub struct Now<'a> {
    /// The user's words so far.
    pub words: &'a str,
    pub cancelled: bool,
    /// Seconds the request has left.
    pub left_s: f64,
    /// A clock that only goes on.
    pub clock_s: f64,
}

/// What the caller does next.
#[derive(Clone, Debug)]
pub enum Step {
    /// Wait for the model to be free, and hold it until another step than `Ask`. Then call
    /// [`Check::turn`].
    TakeTurn,
    /// Ask the model, for so many seconds and tokens at most, and give its answer to
    /// [`Check::answered`].
    Ask {
        question: Value,
        seconds: f64,
        tokens: u32,
    },
    /// This is what the words allow.
    Done(String),
}

/// What came of asking the model.
#[derive(Clone, Debug)]
pub enum Reply {
    Said(Value),
    Failed,
    Cancelled,
}

/// One check of words, while the model is asked.
#[derive(Debug)]
struct Asking {
    words: String,
    began_s: f64,
    deadline_s: f64,
    candidate: Task,
    again: bool,
}

#[derive(Debug)]
pub struct Check {
    pub work: Work,
    /// How it went, in numbers and fixed words.
    pub metrics: Map<String, Value>,
    previous: String,
    unfinished: String,
    is_answer: bool,
    /// The longest the model may take, by its settings.
    model_s: f64,
    decided: Option<(String, String)>,
    rounds: usize,
    asking: Option<Asking>,
}

/// A private key to compare words by.
pub fn digest(words: &str) -> String {
    sha256(&pyjson::dumps(&words.into()))
}

/// Whether a reply did something, by what is kept of its actions.
///
/// A reply that changed a site ends with the server's words on it, never with a question. So one that asks
/// only listed the sites, or was refused.
pub fn did_something(actions: &Value) -> bool {
    actions.as_str().map_or_else(
        || is_something(actions),
        |names| {
            let mut names = names.split(", ");
            names.any(|name| !name.is_empty() && name != "site_manage")
        },
    )
}

fn first(text: &str, characters: usize) -> String {
    text.chars().take(characters).collect()
}

/// One choice of a question.
static CHOICE: LazyLock<Regex> =
    LazyLock::new(|| words::pattern(r"^(?:{digit}{1,2}[.)]|[-*•]){space}"));

/// Whether a reply did nothing but ask: it ends with a question, or one with its choices.
fn asked_back(reply: &Message) -> bool {
    if reply.stopped || reply.acted {
        return false;
    }
    let lines = lines(&reply.content).map(|line| line.trim_matches(is_space));
    let mut lines: Vec<_> = lines.filter(|line| !line.is_empty()).collect();
    while lines
        .last()
        .is_some_and(|line| CHOICE.is_match(line).unwrap_or(false))
    {
        lines.pop();
    }
    let last = lines
        .last()
        .map(|line| line.trim_end_matches(['*', '_', ' ']));
    last.is_some_and(|line| line.ends_with('?'))
}

/// The user's request whose work waits for the answer to a question. Only their own words count.
fn open_request(history: &[Message]) -> &str {
    let mut asked = "";
    for pair in history.rchunks_exact(2).take(FACTS.web.asked) {
        if pair[0].role != "user" || !asked_back(&pair[1]) {
            break;
        }
        asked = &pair[0].content;
    }
    asked
}

impl Check {
    /// `prior_task` and `prior_goal` are the keys of what the request before this one left to do.
    pub fn new(
        work: Work,
        history: &[Message],
        (prior_task, prior_goal): (&str, &str),
        model_s: f64,
    ) -> Self {
        let last = match history {
            [.., user, reply] if user.role == "user" && !reply.stopped => &*user.content,
            _ => "",
        };
        let goes_on = !last.is_empty() && digest(last) == prior_task && !prior_goal.is_empty();
        let mut users = history
            .iter()
            .rev()
            .filter(|message| message.role == "user");
        let goal = users.find(|message| goes_on && digest(&message.content) == prior_goal);
        let unfinished = goal.map_or("", |message| &message.content);
        let earlier = FACTS.web.earlier_characters;
        let asked = if unfinished.is_empty() {
            first(open_request(history), earlier)
        } else {
            String::new()
        };
        Self {
            work,
            metrics: Map::new(),
            previous: first(last, earlier),
            is_answer: !asked.is_empty(),
            unfinished: if unfinished.is_empty() {
                asked
            } else {
                unfinished.into()
            },
            model_s,
            decided: None,
            rounds: 0,
            asking: None,
        }
    }

    fn note(&mut self, status: &str) {
        self.metrics.insert("status".into(), status.into());
    }

    fn count(&mut self, key: &str, more: i64) {
        let so_far = self.metrics.get(key).and_then(Value::as_i64).unwrap_or(0);
        self.metrics
            .insert(key.into(), so_far.saturating_add(more).into());
    }

    /// The user added words. What they ruled out holds until the next check.
    pub fn added(&mut self) {
        self.work
            .task
            .0
            .retain(|key, _| lists(&FACTS.web.kept, key));
    }

    /// Begins to find out what the words allow. Another call while one is under way starts again: the
    /// answer to a question asked before is then not given to [`Check::answered`].
    pub fn begin(&mut self, now: &Now) -> Step {
        (self.rounds, self.asking) = (0, None);
        self.round(now)
    }

    fn round(&mut self, now: &Now) -> Step {
        if let Some(status) = interrupted(now, None) {
            self.note(status);
            self.metrics.insert("finish".into(), "interrupted".into());
            return Step::Done(READ.into());
        }
        if let Some((_, label)) = self
            .decided
            .as_ref()
            .filter(|(words, _)| words == now.words)
        {
            return Step::Done(label.clone());
        }
        self.added();
        self.work.task.set("words", now.words);
        self.work.task.set("scope", UNFINISHED);
        self.note("timeout");
        self.metrics.insert("finish".into(), "interrupted".into());
        self.asking = Some(Asking {
            words: now.words.into(),
            began_s: now.clock_s,
            deadline_s: f64::INFINITY,
            candidate: Task::default(),
            again: false,
        });
        Step::TakeTurn
    }

    /// The model is free.
    pub fn turn(&mut self, now: &Now, is_file: impl Fn(&str) -> bool) -> Step {
        let Some(mut asking) = self.asking.take() else {
            return Step::Done(READ.into());
        };
        if now.cancelled {
            return self.cancelled(&asking, now);
        }
        let seconds = FACTS.web.answer_s.min(now.left_s).min(self.model_s);
        if seconds <= 0.0 {
            return self.ended(&asking, UNFINISHED.into(), now);
        }
        asking.deadline_s = now.clock_s + seconds;
        self.ask(asking, now, is_file)
    }

    fn ask(&mut self, asking: Asking, now: &Now, is_file: impl Fn(&str) -> bool) -> Step {
        let seconds = now.left_s.min(asking.deadline_s - now.clock_s);
        if seconds <= 0.0 {
            return self.judged(asking, UNFINISHED.into(), now, is_file);
        }
        self.count("calls", 1);
        let question = self.question(&asking.words);
        self.asking = Some(asking);
        Step::Ask {
            question,
            seconds,
            tokens: FACTS.web.tokens,
        }
    }

    /// What the model is asked: the user's own words, and nothing of what the request read.
    pub fn question(&self, words: &str) -> Value {
        let mut asked = json!({"request": words});
        if !self.previous.is_empty() {
            asked["previous_user"] = self.previous.clone().into();
        }
        let mut tool = FACTS.web.tool.clone();
        if self.unfinished.is_empty() {
            let fields = &mut tool["function"]["parameters"]["properties"];
            if let Some(fields) = fields.as_object_mut() {
                fields.shift_remove("continuation");
            }
        } else {
            asked["unfinished_user"] = self.unfinished.clone().into();
        }
        if self.is_answer {
            asked["answers_question"] = true.into();
        }
        json!({
            "messages": [
                {"role": "system", "content": FACTS.web.prompt.concat()},
                {"role": "user", "content": pyjson::dumps_letters(&asked)},
            ],
            "tools": [tool],
        })
    }

    /// The model answered, or did not. `is_file` says whether a path below the user's folder is a file,
    /// and no link to one.
    pub fn answered(&mut self, reply: &Reply, now: &Now, is_file: impl Fn(&str) -> bool) -> Step {
        let Some(mut asking) = self.asking.take() else {
            return Step::Done(READ.into());
        };
        let said = match reply {
            Reply::Said(said) => said,
            Reply::Cancelled => return self.cancelled(&asking, now),
            Reply::Failed => {
                let late = now.clock_s >= asking.deadline_s || now.left_s <= 0.0;
                self.note(if late { "timeout" } else { "failed" });
                return self.ended(&asking, UNFINISHED.into(), now);
            }
        };
        let mut label = self.label(said, &mut asking, now);
        let time = now.left_s.min(asking.deadline_s - now.clock_s) > 0.0;
        let same = now.words == asking.words;
        if self.metrics["status"] == "cutoff" && time && !now.cancelled && same && !asking.again {
            asking.again = true;
            return self.ask(asking, now, is_file);
        }
        if let Some(status) = interrupted(now, Some(asking.deadline_s)) {
            self.note(status);
            label = UNFINISHED.into();
        } else if !same {
            self.note("invalid");
            label = UNFINISHED.into();
        }
        self.judged(asking, label, now, is_file)
    }

    /// The label in an answer of the model; what else it read goes into the candidate.
    fn label(&mut self, said: &Value, asking: &mut Asking, now: &Now) -> String {
        for key in ["prompt_tokens", "completion_tokens"] {
            let count = said["usage"][key].as_i64();
            if let Some(count) = count.filter(|count| (0..=1_000_000_000).contains(count)) {
                self.count(key, count);
            }
        }
        let finish = said["finish_reason"].as_str().unwrap_or("other");
        let known = ["tool_calls", "stop", "length"].contains(&finish);
        self.metrics
            .insert("finish".into(), if known { finish } else { "other" }.into());
        let label = decode(&said["tool_calls"], &mut asking.candidate);
        let no_prose = match &said["content"] {
            Value::Null => true,
            content => content.as_str() == Some(""),
        };
        if let Some(status) = interrupted(now, Some(asking.deadline_s)) {
            self.note(status);
        } else if finish == "length" {
            self.note("cutoff");
        } else if let Some(label) = label.filter(|_| finish == "tool_calls" && no_prose) {
            self.note(&label.to_lowercase());
            return label;
        } else {
            self.note("invalid");
        }
        UNFINISHED.into()
    }

    /// Binds what the model claims to the user's words.
    fn judged(
        &mut self,
        mut asking: Asking,
        mut label: String,
        now: &Now,
        is_file: impl Fn(&str) -> bool,
    ) -> Step {
        unlimited(&mut asking.candidate, &asking.words, &self.unfinished);
        if self.metrics["status"] == *label.to_lowercase() {
            let candidate = &mut asking.candidate;
            label = bind(
                candidate,
                &asking.words,
                &self.unfinished,
                label,
                &self.previous,
                self.is_answer,
            );
            self.note(&label.to_lowercase());
            self.work.task = std::mem::take(candidate);
            self.work.task.set("words", &*asking.words);
            self.work.task.set("scope", &*label);
            self.work.bind_target(is_file);
        } else {
            // Words added meanwhile void the label, not a limit already set.
            for limit in &FACTS.web.limits {
                if asking.candidate.is(limit) {
                    self.work.task.set(limit, "yes");
                }
            }
        }
        self.ended(&asking, label, now)
    }

    fn cancelled(&mut self, asking: &Asking, now: &Now) -> Step {
        self.note("cancelled");
        self.ended(asking, READ.into(), now)
    }

    /// One round is over. Words that grew meanwhile are checked again, a few times.
    fn ended(&mut self, asking: &Asking, label: String, now: &Now) -> Step {
        let took = ((now.clock_s - asking.began_s) * 1000.0).round().max(0.0);
        self.count("elapsed_ms", took as i64);
        self.decided = Some((asking.words.clone(), label.clone()));
        if interrupted(now, None).is_some() {
            return Step::Done(READ.into());
        }
        if now.words == asking.words {
            return Step::Done(label);
        }
        self.rounds += 1;
        if self.rounds >= FACTS.web.rounds {
            return Step::Done(READ.into());
        }
        self.round(now)
    }
}

fn interrupted(now: &Now, deadline_s: Option<f64>) -> Option<&'static str> {
    if now.cancelled {
        return Some("cancelled");
    }
    let late = deadline_s.is_some_and(|deadline| now.clock_s >= deadline);
    (now.left_s <= 0.0 || late).then_some("timeout")
}

/// The fields of an object in order, with one that is written twice.
struct Pairs(Vec<(String, Value)>);

impl<'de> Deserialize<'de> for Pairs {
    fn deserialize<D: serde::Deserializer<'de>>(from: D) -> Result<Self, D::Error> {
        struct Fields;
        impl<'de> serde::de::Visitor<'de> for Fields {
            type Value = Pairs;
            fn expecting(&self, out: &mut std::fmt::Formatter) -> std::fmt::Result {
                out.write_str("an object")
            }
            fn visit_map<A: serde::de::MapAccess<'de>>(
                self,
                mut map: A,
            ) -> Result<Pairs, A::Error> {
                let mut pairs = vec![];
                while let Some(pair) = map.next_entry()? {
                    pairs.push(pair);
                }
                Ok(Pairs(pairs))
            }
        }
        from.deserialize_map(Fields)
    }
}

/// Reads the one call that the model must answer with. Anything unknown, doubled or of another kind makes
/// the whole answer none.
fn decode(calls: &Value, task: &mut Task) -> Option<String> {
    let [call] = &calls.as_array()?[..] else {
        return None;
    };
    let asked = &FACTS.web.tool["function"];
    if call["type"] != "function" || call["function"]["name"] != asked["name"] {
        return None;
    }
    let args = call["function"]["arguments"].as_str()?;
    if args.chars().count() > FACTS.web.argument_characters {
        return None;
    }
    let pairs = serde_json::from_str(args)
        .ok()
        .or_else(|| serde_json::from_slice(&pyjson::whole_characters(args.as_bytes())?).ok());
    let Pairs(pairs) = pairs?;
    let known = asked["parameters"]["properties"].as_object()?;
    let mut fields = Map::new();
    for (name, value) in pairs {
        let how = known.get(&name)?;
        let is_kind = match how["type"].as_str()? {
            "boolean" => value.is_boolean(),
            _ => value.is_string(),
        };
        let choices = how["enum"].as_array();
        if !is_kind
            || choices.is_some_and(|choices| !choices.contains(&value))
            || fields.insert(name, value).is_some()
        {
            return None;
        }
    }
    let label = fields.get("label")?.as_str()?.to_owned();
    let text = |name: &str| fields.get(name).and_then(Value::as_str);
    let site = text("site").unwrap_or("none");
    for (name, how) in known {
        if how["type"] == "boolean" {
            let yes = fields.get(name) == Some(&Value::Bool(true));
            task.set(name, if yes { "yes" } else { "no" });
        }
    }
    task.set("public_request", text("public_request").unwrap_or_default());
    task.set("limit_words", text("limit_words").unwrap_or_default());
    task.set("site", site);
    task.set("project", text("project").unwrap_or_default());
    if let Some(meant) = text("site_meant") {
        task.set("site_meant", meant);
        task.set("site_words", strip(text("site_words").unwrap_or_default()));
    }
    Some(label)
}

/// Drops what the check claimed, but not a limit that the user set. Of one to a folder, only what they name
/// may change then.
fn declined(candidate: &mut Task) -> String {
    let is_limited = candidate.is("only_project");
    candidate.0.retain(|key, _| lists(&FACTS.web.limits, key));
    if is_limited {
        candidate.set("only_project", "yes");
    }
    READ.into()
}

fn strip(text: &str) -> &str {
    text.trim_matches(is_space)
}

/// Whether the user's words ask for this themselves, and do not only quote it.
fn shares(quote: &str, said: &str) -> bool {
    let plain = words::instruction_text(quote);
    let plain = strip(&plain);
    !plain.is_empty() && said.contains(quote) && words::instruction_text(said).contains(plain)
}

/// Drops a limit that the check cannot show in the user's words: a wrong guess would stop all of the work.
/// One of a request that goes on holds too, unless these words ask for a change themselves.
fn unlimited(candidate: &mut Task, said: &str, unfinished: &str) {
    let quote = strip(candidate.get("limit_words")).to_owned();
    candidate.0.remove("limit_words");
    let is_new = shares(&quote, said);
    let goes_on = candidate.is("continuation") && shares(&quote, unfinished);
    for limit in &FACTS.web.limits {
        let is_open = limit == "no_changes" && !matches!(candidate.get("site"), "" | "none");
        if candidate.is(limit) && !is_new && (is_open || !goes_on) {
            candidate.set(limit, "no");
        }
    }
}

/// Holds what the model claims to what the user wrote: a wish to publish, work to go on with, a folder.
fn bind(
    candidate: &mut Task,
    said: &str,
    unfinished: &str,
    label: String,
    previous: &str,
    is_answer: bool,
) -> String {
    if candidate.get("site") == "public" {
        let quote = strip(candidate.get("public_request"));
        // The answer to a question belongs to the request that it is about. Of a request that was cut
        // nobody can say what it only quotes.
        let is_whole = unfinished.chars().count() < FACTS.web.earlier_characters;
        let goes_on = is_answer && candidate.is("continuation") && is_whole;
        if !shares(quote, said) && !(goes_on && shares(quote, unfinished)) {
            candidate.set("site", "none");
        }
    }
    if candidate.is("continuation") {
        if unfinished.is_empty() {
            return declined(candidate);
        }
        candidate.set("constraints", unfinished);
        candidate.set("goal", digest(unfinished));
    }
    let target = strip(candidate.get("project")).to_owned();
    if target.is_empty() {
        return label;
    }
    let constraints = candidate.get("constraints").to_owned();
    let texts = [said, &constraints];
    let whole = WHOLE.contains(&&*target);
    if whole && words::names_all(&target, &texts) {
        candidate.set("project", "");
        return label;
    }
    let project = target.strip_prefix("/workspace/").unwrap_or(&target);
    let project = project
        .strip_prefix("./")
        .unwrap_or(project)
        .trim_end_matches('/');
    if !project.is_empty() && words::names_folder(project, &texts) {
        candidate.set("project", project);
    } else if !project.is_empty() && words::names_folder(project, &[previous]) {
        // An earlier message can say where, never that something may be done.
        candidate.set("project", project);
        candidate.set("referenced_project", project);
    } else if candidate.is("only_project")
        || words::is_elsewhere(project) && said.contains(&*target)
    {
        // The user set a limit that cannot be placed, or named a folder outside of theirs.
        return declined(candidate);
    } else {
        candidate.set("project", ""); // the check made the name up
    }
    label
}
