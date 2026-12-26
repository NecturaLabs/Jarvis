//! The calls of a request as the page shows them: what each was asked, how it ended and what it gave.
//! `webchat/steps.py` keeps them with the reply.
//!
//! Every word is masked and cut here.

use std::{
    collections::{HashMap, VecDeque},
    sync::LazyLock,
    time::{Duration, Instant},
};

use jarvis_contracts::CHOICES;
use jarvis_program::pyjson::dumps_letters;
use jarvis_secrets::masked_value;
use jarvis_tools_web::address;
use regex_lite::Regex;
use serde::Deserialize;
use serde_json::{Map, Value, json};

use super::{
    super::lines::category,
    events::{Events, Unheard},
};
use crate::{
    shown::{
        self, LABELS, LONGEST_ARGUMENTS, LONGEST_CALL, LONGEST_OUTPUT, LONGEST_SUMMARY,
        LONGEST_TOOL, MOST_STEPS, OPERATIONS, OTHER, ROOM_FOR_A_NOTE,
    },
    words::{split, strip},
};

type Object = Map<String, Value>;

/// The short name of an operation, as a coding agent's log names its tools.
const NAMES: [(&str, &str); 31] = CHOICES.at("step_name").pairs();
/// The arguments that say what a call is about, in the order looked for.
const ABOUT: [&str; 11] = CHOICES.at("step_about").list();
/// Those of them that are words.
const QUOTED: [&str; 4] = CHOICES.at("step_quoted").list();
/// The page shows what these do in another way, or not at all.
const HIDDEN: [&str; 5] = [
    "no_action",
    "think_harder",
    "stay_quiet",
    "todo_write",
    "use_tools",
];
/// Their arguments hold what a document says, or what is to be taken out of one.
const UNTOLD: [&str; 5] = [
    "create_document",
    "edit_document",
    "redact_docx",
    "redact_xlsx",
    "redact_pdf",
];
const MOST_RESULTS: i64 = 9999;

/// What a search listed, one match for each, and what one and several of them are called.
static LISTED: LazyLock<HashMap<String, (Regex, [String; 2])>> = LazyLock::new(|| {
    #[derive(Deserialize)]
    struct Choices {
        step_counted: HashMap<String, [String; 3]>,
    }
    let choices: Choices =
        serde_json::from_str(include_str!("../../../../../contracts/choices.json"))
            .expect("contracts/choices.json says what a search lists");
    let counted = choices.step_counted.into_iter();
    let counted = counted.map(|(op, [listed, one, many])| {
        let listed = Regex::new(&listed).expect("a pattern");
        (op, (listed, [one, many]))
    });
    counted.collect()
});
/// How the first line of a page ends.
static ADDRESS: LazyLock<Option<Regex>> =
    LazyLock::new(|| Regex::new(r":(?: +https?://\S*)?$").ok());

/// The steps that began, by the name of their call. A model may give two calls the same one.
#[derive(Default)]
pub struct Steps(HashMap<String, VecDeque<Open>>);

struct Open {
    id: u64,
    began: Instant,
    /// How long it took, once that is known before the engine tells its end.
    took: Option<Duration>,
}

/// `raw` as it is shown: words as they are, anything else as JSON.
fn value(raw: &Value) -> String {
    match raw {
        Value::String(words) => words.clone(),
        other => dumps_letters(other),
    }
}

/// What a call is about, for the line beside its name.
fn about(args: &Object, mask: &impl Fn(&str) -> String) -> String {
    for name in ABOUT {
        let words = args.get(name).and_then(Value::as_str).unwrap_or_default();
        let mut words = split(words).collect::<Vec<_>>().join(" ");
        if words.is_empty() {
            continue;
        }
        if ["url", "source"].contains(&name) {
            // Masked first: a password in an address is known by what stands before it.
            words = mask(&words);
            let short = words.strip_prefix("https://");
            let short = short.or(words.strip_prefix("http://"));
            words = short.unwrap_or(&words).to_owned();
        }
        let is_quoted = QUOTED.contains(&name) && !words.contains('"');
        return if is_quoted {
            format!("\"{words}\"")
        } else {
            words
        };
    }
    if let Some(number) = args.get("result").filter(|it| it.is_i64() || it.is_u64()) {
        return format!("search result #{number}");
    }
    let args = args.iter();
    let args = args.map(|(name, raw)| format!("{name}={}", value(raw)));
    args.collect::<Vec<_>>().join(", ")
}

/// The line under a call: what it found, not the words it was asked with.
fn summary(op: &str, text: &str, ok: bool) -> String {
    if let Some((listed, names)) = LISTED.get(op).filter(|_| ok) {
        let count = listed.find_iter(text).count();
        if count > 0 {
            return format!("{count} {}", names[usize::from(count != 1)]);
        }
    }
    let mut lines = shown::lines(text).map(strip);
    let mut first = lines.find(|line| !line.is_empty()).unwrap_or_default();
    let is_page = ok && ["web_read", "browser_open"].contains(&op);
    if let Some(page) = first.strip_prefix("Page ").filter(|_| is_page) {
        let end = ADDRESS.as_ref().and_then(|end| end.find(page));
        first = &page[..end.map_or(page.len(), |end| end.start())];
    }
    match strip(first.strip_suffix(':').unwrap_or(first)) {
        "" if ok => "Done",
        "" => "Failed",
        first => first,
    }
    .to_owned()
}

/// The name shown for an operation, also for one that nobody has.
fn name(op: &str) -> String {
    if let Some((_, name)) = NAMES.iter().find(|(known, _)| *known == op) {
        return (*name).to_owned();
    }
    let words = op.replace('_', " ");
    let mut letters = strip(&words).chars();
    let first = letters.next().into_iter().flat_map(char::to_uppercase);
    let rest = letters.flat_map(char::to_lowercase);
    let name: String = first.chain(rest).take(LONGEST_TOOL).collect();
    if name.is_empty() {
        "Tool".to_owned()
    } else {
        name
    }
}

/// The one file or host that a call is about, or "".
fn target(action: &str, args: &Object) -> String {
    let words = |name: &str| args.get(name).and_then(Value::as_str);
    match action {
        "folder" | "read" | "write" | "file_search" => {
            let path = words("path").unwrap_or_default();
            let below = path.strip_prefix("./").unwrap_or(path);
            let is_hidden = below.split('/').any(|part| part.starts_with('.'));
            let is_elsewhere = path.starts_with('/') && !path.starts_with("/workspace/");
            if is_hidden || is_elsewhere {
                return String::new();
            }
            let path = path.trim_end_matches('/');
            path.rsplit('/').next().unwrap_or(path).to_owned()
        }
        "page" | "open_page" => {
            let result = args.get("result").and_then(Value::as_i64);
            if let Some(result) = result.filter(|it| (1..=MOST_RESULTS).contains(it)) {
                return format!("Search result #{result}");
            }
            words("url")
                .or(words("source"))
                .map_or_else(String::new, address::host)
        }
        _ => String::new(),
    }
}

/// How a call ended, for its mark.
fn how(outcome: &str) -> &'static str {
    match outcome {
        "ok" => "done",
        "blocked" => "blocked",
        "cancelled" => "stopped",
        "uncertain" => "unconfirmed",
        _ => "failed",
    }
}

fn fields(value: Value) -> Object {
    match value {
        Value::Object(fields) => fields,
        _ => Object::new(),
    }
}

impl Events {
    /// `text` masked and cut, or "" when it cannot be shown.
    fn shows(&self, text: &str, most: usize) -> String {
        let clean = self.shown.cut(text, most).unwrap_or_default();
        let fits = clean.chars().count() <= most + ROOM_FOR_A_NOTE;
        if fits { clean } else { String::new() }
    }

    /// A call of the model began. `op` is its name as the page knows it.
    pub async fn called(&mut self, key: &str, op: &str, args: &Object) -> Result<(), Unheard> {
        if HIDDEN.contains(&op) || self.count >= MOST_STEPS as u64 {
            return Ok(());
        }
        self.count += 1;
        let known = OPERATIONS.contains(&op);
        let [action, label] = if known { LABELS.at(op).list() } else { OTHER };
        let mut step = fields(json!({
            "kind": "tool",
            "step_id": self.count,
            "label": label,
            "action": action,
            "op": if known { op } else { "" },
        }));
        let mask = |text: &str| self.shown.masked(text).unwrap_or_default();
        let mut words = vec![("name", self.shows(&name(op), LONGEST_TOOL))];
        if !UNTOLD.contains(&op) {
            // By the names of the arguments first: a password alone has no shape that shows it.
            let args = fields(masked_value(&args.clone().into(), &mask));
            let given = args
                .iter()
                .map(|(name, raw)| format!("{name}: {}", value(raw)));
            let given = given.collect::<Vec<_>>().join("\n");
            words.push(("call", self.shows(&about(&args, &mask), LONGEST_CALL)));
            words.push(("input", self.shows(&given, LONGEST_ARGUMENTS)));
        }
        let target = target(action, args);
        if self.shown.is_target(action, &target).unwrap_or_default() {
            words.push(("detail", target));
        }
        let words = words.into_iter().filter(|(_, words)| !words.is_empty());
        step.extend(words.map(|(name, words)| (name.to_owned(), words.into())));
        let open = self.open.0.entry(key.to_owned()).or_default();
        open.push_back(Open {
            id: self.count,
            began: Instant::now(),
            took: None,
        });
        self.step(step).await
    }

    /// The tool is done with this call. The engine tells the ends in the order of the calls, so one
    /// that ran beside a slower one would be shown with the time of that.
    pub fn is_done(&mut self, key: &str) {
        let mut open = self.open.0.get_mut(key).into_iter().flatten();
        if let Some(open) = open.find(|open| open.took.is_none()) {
            open.took = Some(open.began.elapsed());
        }
    }

    /// A call that began has ended, by the engine's `result` event.
    pub async fn returned(&mut self, key: &str, op: &str, event: &Object) -> Result<(), Unheard> {
        let open = self.open.0.get_mut(key).and_then(VecDeque::pop_front);
        let Some(Open { id, began, took }) = open else {
            return Ok(());
        };
        let words = |name: &str| event.get(name).and_then(Value::as_str).unwrap_or_default();
        let (outcome, text) = (how(words("outcome")), words("text"));
        let ok = outcome == "done";
        let took = took.unwrap_or_else(|| began.elapsed());
        let seconds = (took.as_secs_f64() * 10.0).round_ties_even() / 10.0;
        let done = json!({
            "kind": "tool_done",
            "step_id": id,
            "label": "Thinking",
            "outcome": outcome,
            "ok": ok,
            "seconds": seconds,
        });
        self.step(fields(done)).await?;
        let mut detail = fields(json!({"kind": "tool_detail", "step_id": id}));
        let words = [
            (
                "summary",
                self.shows(&summary(op, text, ok), LONGEST_SUMMARY),
            ),
            ("output", self.shows(text, LONGEST_OUTPUT)),
        ];
        let words = words.into_iter().filter(|(_, words)| !words.is_empty());
        detail.extend(words.map(|(name, words)| (name.to_owned(), words.into())));
        if detail.len() > 2 {
            self.step(detail).await?;
        }
        let how = json!({"kind": "tool_detail", "step_id": id, "category": category(event)});
        self.step(fields(how)).await
    }
}

#[cfg(test)]
mod tests {
    use tokio::sync::mpsc;

    use super::{super::TurnEvent, *};
    use crate::shown::Shown;

    fn object(value: Value) -> Object {
        value.as_object().cloned().unwrap()
    }

    fn events() -> (Events, mpsc::Receiver<TurnEvent>) {
        let told = json!({"private": ["/srv/secret"], "receipt_label": "Done", "receipt": "^$"});
        let shown = Shown::new(serde_json::from_value(told).unwrap()).unwrap();
        let (to, told) = mpsc::channel(16);
        (Events::new(to, shown.into()), told)
    }

    fn told(told: &mut mpsc::Receiver<TurnEvent>) -> Vec<Value> {
        let mut steps = Vec::new();
        while let Ok(TurnEvent::Step(step)) = told.try_recv() {
            steps.push(step.into());
        }
        steps
    }

    #[test]
    fn a_call_is_named_by_what_it_is_about() {
        let mask = |text: &str| text.replace("hunter2", "[redacted]");
        for (args, line) in [
            (json!({"path": "a.md", "query": " two  words "}), "a.md"),
            (json!({"query": " two  words "}), "\"two words\""),
            (json!({"query": "the \"best\""}), "the \"best\""),
            (
                json!({"url": "https://me:hunter2@site.example/x"}),
                "me:[redacted]@site.example/x",
            ),
            (json!({"result": 3}), "search result #3"),
            (
                json!({"query": " ", "deep": true, "in": ["é"]}),
                "query= , deep=true, in=[\"é\"]",
            ),
            (json!({}), ""),
        ] {
            assert_eq!(about(&object(args), &mask), line);
        }
        for (op, shown) in [
            ("run_command", "Bash"),
            ("sing_a_SONG", "Sing a song"),
            ("__", "Tool"),
            ("", "Tool"),
        ] {
            assert_eq!(name(op), shown);
        }
        assert_eq!(name(&"x".repeat(90)).len(), LONGEST_TOOL);
    }

    #[test]
    fn a_line_says_what_was_found() {
        let results = "1. One\n   https://a.example\n2. Two\n   https://b.example\n";
        for (op, text, ok, line) in [
            ("web_search", results, true, "2 results"),
            ("web_search", &results[..30], true, "1 result"),
            ("web_search", results, false, "1. One"),
            ("web_search", "Nothing:", true, "Nothing"),
            (
                "web_read",
                "Page The pier (a.example): https://a.example/x",
                true,
                "The pier (a.example)",
            ),
            ("web_read", "Page The pier", false, "Page The pier"),
            ("run_command", "\n\u{1c} \r\n exit 0 \nmore", true, "exit 0"),
            ("run_command", " \n", true, "Done"),
            ("run_command", "", false, "Failed"),
            (
                "web_search",
                "Results for 'x':\n7. One (a.example)\n   https://a.example/\n   Snippet.\n\
                 Result 7, One (a.example):\n1. a numbered line of the page read",
                true,
                "1 result",
            ),
            (
                "image_search",
                "Pictures for 'panda':\n1. Panda (zoo.example), 800x600 [image_id i1]\n\
                 2. Cub (zoo.example), 640x480 [image_id i2]",
                true,
                "2 pictures",
            ),
            (
                "reddit_search",
                "Reddit threads for 'kettle':\n1. r/Coffee: Descaling (score 4, 2 comments) \
                 [post_id abc123]\n   It works.",
                true,
                "1 thread",
            ),
            (
                "web_read",
                "Page News | Today (www.site.example), read in the browser:\nGAMES",
                true,
                "News | Today (www.site.example), read in the browser",
            ),
            (
                "browser_open",
                "Page News | Today (www.site.example): https://www.site.example/news\nText, part 1:",
                true,
                "News | Today (www.site.example)",
            ),
        ] {
            assert_eq!(summary(op, text, ok), line, "{op} {text}");
        }
    }

    #[test]
    fn only_a_plain_name_of_a_file_or_a_host_is_a_target() {
        for (action, args, name) in [
            ("read", json!({"path": "./notes/tides.md/"}), "tides.md"),
            ("read", json!({"path": "/workspace/a b.md"}), "a b.md"),
            ("read", json!({"path": "/etc/passwd"}), ""),
            ("write", json!({"path": "notes/.env"}), ""),
            ("page", json!({"result": 12}), "Search result #12"),
            (
                "page",
                json!({"result": 10_000, "url": "https://Site.example:80/x"}),
                "site.example",
            ),
            (
                "page",
                json!({"source": "https://video.example/v"}),
                "video.example",
            ),
            ("command", json!({"command": "ls"}), ""),
        ] {
            assert_eq!(target(action, &object(args)), name);
        }
    }

    #[tokio::test]
    async fn a_call_is_shown_with_its_end_and_never_with_a_secret() {
        let (mut events, mut steps) = events();
        let args =
            object(json!({"path": "/srv/secret/a", "password": "swordfish", "content": "x"}));
        events.called("a", "write_file", &args).await.unwrap();
        // The same name again is another call.
        events.called("a", "create_document", &args).await.unwrap();
        events.called("b", "think_harder", &args).await.unwrap();
        let end = object(json!({"outcome": "blocked", "reason": "edit_scope", "text": "No."}));
        for (key, op) in [
            ("a", "write_file"),
            ("a", "create_document"),
            ("a", "x"),
            ("b", "x"),
        ] {
            events.returned(key, op, &end).await.unwrap();
        }
        let steps = told(&mut steps);
        assert!(!json!(steps).to_string().contains("swordfish"));
        assert!(!json!(steps).to_string().contains("/srv/secret"));
        assert_eq!(
            (&steps[0]["step_id"], &steps[0]["action"]),
            (&json!(1), &json!("write"))
        );
        assert_eq!(steps[1].get("input"), None);
        let ends: Vec<_> = steps
            .iter()
            .filter(|step| step["kind"] == "tool_done")
            .collect();
        assert_eq!(ends.len(), 2);
        assert_eq!(
            (&ends[0]["step_id"], &ends[0]["outcome"]),
            (&json!(1), &json!("blocked"))
        );
        assert!(steps.iter().any(|step| step["category"] == "scope"));
    }

    /// Nor with what a document says, nor with where Jarvis's own preview is.
    #[tokio::test]
    async fn what_a_call_was_asked_is_shown_without_its_secrets() {
        for (op, args, shown) in [
            (
                "watch_video",
                json!({"source": "https://user:password@video.example/watch?v=1"}),
                [
                    "[redacted]@video.example/watch?v=1",
                    concat!("source: https:", "//[redacted]@video.example/watch?v=1"),
                    "video.example",
                ],
            ),
            (
                "run_command",
                json!({"command": "echo sk-abcdefghij\u{1b}[1mREST1234567890"}),
                ["echo [redacted]", "command: echo [redacted]", ""],
            ),
            (
                "host_plugin",
                json!({"command": "login", "password": "hunter2", "with": {"api_key": "b1", "tries": 2}}),
                [
                    "login",
                    "command: login\npassword: [redacted]\nwith: {\"api_key\": \"[redacted]\", \"tries\": 2}",
                    "",
                ],
            ),
            (
                "browser_act",
                json!({"page": "127.0.0.1:46570/index.html", "key": "Tab"}),
                [
                    "page=[internal address]/index.html, key=Tab",
                    "page: [internal address]/index.html\nkey: Tab",
                    "",
                ],
            ),
            (
                "edit_document",
                json!({"path": "a.docx", "changes": [{"target": "Name", "value": "of the user"}]}),
                ["", "", "a.docx"],
            ),
        ] {
            let (mut events, mut steps) = events();
            events.called("a", op, &object(args)).await.unwrap();
            let steps = told(&mut steps);
            let given = ["call", "input", "detail"].map(|it| steps[0][it].as_str().unwrap_or(""));
            assert_eq!(given, shown, "{op}");
        }
    }

    #[tokio::test]
    async fn no_more_calls_are_shown_than_a_page_holds() {
        let (mut events, mut steps) = events();
        events.count = MOST_STEPS as u64 - 1;
        for key in ["a", "b"] {
            events
                .called(key, "calculate", &Object::new())
                .await
                .unwrap();
        }
        events
            .returned("b", "calculate", &Object::new())
            .await
            .unwrap();
        assert_eq!(told(&mut steps).len(), 1);
    }
}
