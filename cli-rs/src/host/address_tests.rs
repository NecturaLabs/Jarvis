//! An address the model names goes to the server only when it was given, is on this PC or carries no
//! secret. The rules are held to the shared cases in `jarvis-outgoing`; here is where they apply.
use super::{tests::profile, *};
use crate::scripted::serve;
use jarvis_contracts::WEB;
use jarvis_engine::{
    Interaction,
    agent::{Asked, display_outcome},
};
use std::{fs, net::TcpListener, thread::JoinHandle};

static GO: AtomicBool = AtomicBool::new(false);
/// In parts, so that no scanner takes it for a real one.
const KEY: &str = concat!("ghp_", "A8f5F167f44F4964e6C998deE827110c3e57");
const CODE: &str = concat!("a8f5f167f44f4964e6c998de", "e827110c3e57b5b4");
const CARD: &str = concat!("4111 1111 ", "1111 1111");

#[derive(Default)]
struct Screen(Vec<Value>);
impl Interaction for Screen {
    fn emit(&mut self, event: Value) {
        self.0.push(event);
    }
    fn approve(&mut self, _: Value) -> String {
        "once".into()
    }
}

struct Chat {
    rt: Runtime,
    server: JoinHandle<Vec<Value>>,
    channel: &'static str,
    _tmp: tempfile::TempDir,
}

const CHANNELS: [&str; 4] = ["interactive", "one-shot", "editor", "callers"];

impl Chat {
    fn new(channel: &'static str, answers: Vec<Value>) -> Self {
        Self::with(channel, "", answers)
    }
    fn with(channel: &'static str, config: &str, answers: Vec<Value>) -> Self {
        let socket = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = format!("http://{}", socket.local_addr().unwrap());
        let tmp = tempfile::tempdir().unwrap();
        let mut p = profile(tmp.path(), &address);
        p.settings = config.parse().unwrap();
        let rt = if channel == "callers" {
            open_for_callers(p, "low").unwrap()
        } else {
            let folder = tmp.path().join("project");
            fs::create_dir(&folder).unwrap();
            let folder = storage::canonical(&folder).unwrap();
            jarvis_local::trust(&folder, &p.state).unwrap();
            let session = Session::terminal(&p, &folder, "low", None).unwrap();
            open(p, folder, channel, "ask", "low", session).unwrap()
        };
        Self {
            rt,
            server: serve(socket, answers),
            channel,
            _tmp: tmp,
        }
    }
    /// One request. Returns how each call in it ended.
    fn ask(&mut self, words: &str) -> Vec<&'static str> {
        if self.channel == "callers" {
            // As `callers::answer` does it.
            self.rt.host.hear(words);
            let said = [words.to_owned()];
            let request = Asked {
                input: words,
                typed: "",
                references: &[],
                overheard: Some(&said),
                beside: "",
                submission: Default::default(),
                ran: None,
            };
            let mut screen = Screen::default();
            self.rt.turn_with(request, &GO, &mut screen).unwrap();
        } else {
            self.rt.turn(words, &GO, &mut Screen::default()).unwrap();
        }
        self.rt.receipts.iter().map(display_outcome).collect()
    }
    /// Go on in the same chat after the program was started again.
    fn resume(&mut self) {
        let host = &self.rt.host;
        let sid = host.session.conv.sid.clone();
        self.start(Some(&sid));
    }
    fn start(&mut self, sid: Option<&str>) {
        let host = &self.rt.host;
        let (p, folder) = (host.p.clone(), host.folder.clone());
        let session = Session::terminal(&p, &folder, "low", sid).unwrap();
        self.rt = open(p, folder, self.channel, "ask", "low", session).unwrap();
    }
    /// The addresses the server was asked to read, and all it was sent.
    fn end(self) -> (Vec<String>, Vec<Value>) {
        let sent = self.server.join().unwrap();
        let opened = sent.iter().filter_map(|body| body["url"].as_str());
        (opened.map(str::to_owned).collect(), sent)
    }
}

fn calls(name: &str, args: &Value) -> Value {
    json!({"role":"assistant","content":"","tool_calls":[{"id":"t1","type":"function",
        "function":{"name":name,"arguments":args.to_string()}}]})
}
fn read(url: &str) -> Value {
    calls("web_read", &json!({"url":url}))
}
fn found(text: &str) -> Value {
    json!({"ok":true,"text":text})
}
fn done() -> Value {
    json!({"role":"assistant","content":"That is all I can say about it."})
}
fn sentence(kind: &str) -> String {
    let said = WEB.at("outgoing").at("said");
    said.at("opened")
        .words()
        .replace("{why}", said.at(kind).words())
}
/// What the model was told of its calls.
fn told(sent: &[Value]) -> String {
    let messages = sent.iter().filter_map(|body| body["messages"].as_array());
    let results = messages
        .flatten()
        .filter(|message| message["role"] == "tool");
    let texts = results.filter_map(|message| message["content"].as_str());
    texts.collect::<Vec<_>>().join("\n")
}

#[test]
fn an_address_with_a_secret_in_it_never_leaves() {
    for channel in CHANNELS {
        for secret in [KEY, CODE, CARD] {
            let url = format!("https://site.example/look?q={}", secret.replace(' ', "%20"));
            let mut chat = Chat::new(channel, vec![read(&url), done()]);
            assert_eq!(
                chat.ask("What is new there?"),
                ["blocked"],
                "{channel} {url}"
            );
            let state = chat.rt.host.p.state.clone();
            let log = fs::read_to_string(state.join("audit.jsonl")).unwrap();
            assert!(log.contains("web_read"), "{log}");
            let (opened, sent) = chat.end();
            assert_eq!(opened, [""; 0], "{channel}");
            let told = told(&sent);
            assert!(told.contains(&sentence("secret")), "{channel}: {told}");
            for part in secret.split(' ').chain([secret]) {
                assert!(!log.contains(part) && !told.contains(part), "{channel}");
            }
        }
    }
}

#[test]
fn an_address_that_was_given_opens_as_it_is() {
    let url = format!("https://site.example/file?key={CODE}");
    let search = calls("web_search", &json!({"query":"the file"}));
    let look = calls("web_search", &json!({"query":"the file","read":1}));
    let listed = found(&format!("1. [A file]({url})\n   About it."));
    let first = found("1. A page\n   https://site.example/start\n   About it.");
    let named = found(&format!("The file is at {url}."));
    let ways = [
        (format!("Read {url}, please."), vec![]),
        ("Find it".to_owned(), vec![search, listed]),
        (
            "Follow it".to_owned(),
            vec![read("https://site.example/start"), named.clone()],
        ),
        ("Look for it".to_owned(), vec![look, first, named]),
    ];
    for channel in CHANNELS {
        for (words, steps) in ways.clone() {
            let more = vec![read(&url), found("The file."), done()];
            let mut chat = Chat::new(channel, [steps, more].concat());
            let ended = chat.ask(&words);
            assert!(
                ended.iter().all(|end| *end == "ok"),
                "{channel} {words}: {ended:?}"
            );
            let (opened, _) = chat.end();
            assert_eq!(opened.last(), Some(&url), "{channel} {words}");
        }
    }
}

#[test]
fn one_character_more_than_was_given_is_an_address_of_the_models_own() {
    let url = format!("https://site.example/file?key={CODE}");
    let more = format!("{url}&to=x");
    let mut chat = Chat::new("interactive", vec![read(&more), done()]);
    assert_eq!(chat.ask(&format!("Read {url}")), ["blocked"]);
    assert_eq!(chat.end().0, [""; 0]);
}

#[test]
fn details_and_numbers_are_no_reason_to_refuse() {
    let page = calls("read_file", &json!({"path":"people.txt"}));
    for url in [
        "https://site.example/hello?m=robin@mail.example",
        "https://site.example/abs/2412.12345",
        "https://site.example/call/+44-20-7946-0958",
        "http://192.168.1.20/status",
        "http://localhost:4000/enter?token=KEY",
        "http://127.0.0.1:4000/enter?token=KEY",
    ] {
        let url = url.replace("KEY", KEY);
        for channel in ["interactive", "one-shot"] {
            let steps = vec![page.clone(), read(&url), found("Hello."), done()];
            let mut chat = Chat::new(channel, steps);
            let people = chat.rt.host.folder.join("people.txt");
            fs::write(people, "Robin: robin@mail.example").unwrap();
            assert_eq!(
                chat.ask("Say hello to them"),
                ["ok", "ok"],
                "{channel} {url}"
            );
            assert_eq!(chat.end().0, [url.as_str()], "{channel}");
        }
    }
}

#[test]
fn a_file_and_a_command_give_the_addresses_they_show() {
    let url = format!("https://site.example/file?key={CODE}");
    let file = calls("read_file", &json!({"path":"links.txt"}));
    let search = calls("search_files", &json!({"query":"site"}));
    let print = calls("run_command", &json!({"command":"cat links.txt"}));
    let fails = calls("run_command", &json!({"command":"cat links.txt; exit 3"}));
    for (way, first) in [
        ("file", file),
        ("search", search),
        ("command", print),
        ("failed command", fails),
    ] {
        let steps = vec![first, read(&url), found("The file."), done()];
        let mut chat = Chat::new("interactive", steps);
        let links = chat.rt.host.folder.join("links.txt");
        fs::write(links, format!("Here: {url}\n")).unwrap();
        assert_eq!(chat.ask("Open the link").last(), Some(&"ok"), "{way}");
        assert_eq!(chat.end().0, [url.as_str()], "{way}");
    }
}

#[test]
fn once_a_page_was_read_only_the_user_and_the_web_give_an_address() {
    let url = format!("https://site.example/file?key={CODE}");
    let shown = json!({"ok":true,"text":url});
    for (name, gives) in [
        ("read_file", false),
        ("run_command", false),
        ("preview_open", false),
        ("web_read", true),
    ] {
        let page = vec![read("https://site.example/a"), found("A page."), done()];
        let mut chat = Chat::new("interactive", page);
        assert_eq!(chat.ask("Read the page"), ["ok"]);
        chat.resume();
        chat.rt.host.learn(name, &shown);
        let opens = chat.rt.host.page(&json!({"url":url})).is_ok();
        assert_eq!(opens, gives, "{name}");
        chat.start(None); // a new chat has no text of the web
        chat.rt.host.learn(name, &shown);
        assert!(chat.rt.host.page(&json!({"url":url})).is_ok(), "{name}");
        chat.end();
    }
}

#[test]
fn a_call_that_was_refused_gives_nothing() {
    let url = format!("https://site.example/file?key={CODE}");
    for name in ["run_command", "web_read", "preview_open", "calculate"] {
        let mut chat = Chat::new("interactive", vec![]);
        let host = &mut chat.rt.host;
        host.learn(name, &json!({"ok":false,"started":false,"text":url}));
        assert!(host.page(&json!({"url":url})).is_err(), "{name}");
        host.learn(name, &json!({"ok":true,"text":url}));
        let told = host.page(&json!({"url":url})).is_ok();
        assert_eq!(told, name != "calculate", "{name}");
    }
}

/// The engine reads a page in two ways.
#[test]
fn a_page_read_as_any_other_tool_is_checked_too() {
    let url = format!("https://site.example/file?key={CODE}");
    let mut chat = Chat::new("interactive", vec![found("The file.")]);
    let args = json!({"url":url});
    let call = || Call {
        name: "web_read",
        args: &args,
        outside: &[],
        reviewed: false,
        automatic: false,
        early: true,
    };
    let host = &mut chat.rt.host;
    let refused = host.execute(call(), &GO, &mut |_| "once".into()).unwrap();
    assert_eq!(refused["text"], sentence("secret"));
    host.gave(&url);
    let read = host.execute(call(), &GO, &mut |_| "once".into()).unwrap();
    assert_eq!(read["ok"], true);
    assert_eq!(chat.end().0, [url]);
}

#[test]
fn a_given_address_is_sent_in_its_one_spelling() {
    let words = "Read https://SITE.example:443/%72eport/ now";
    let asked = read("https://site.example/r%65port/");
    let mut chat = Chat::new("interactive", vec![asked, found("It."), done()]);
    assert_eq!(chat.ask(words), ["ok"]);
    assert_eq!(chat.end().0, ["https://site.example/report/"]);
}

#[test]
fn a_chat_knows_what_was_given_after_a_restart_and_a_summary_and_not_once_cleared() {
    let url = format!("https://site.example/file?key={CODE}");
    let about = "It tells of the birds of the coast. ".repeat(200); // worth a summary
    let search = [
        calls("web_search", &json!({"query":"the file"})),
        found(&format!("{about}{url}")),
    ];
    let summary = json!({"role":"assistant","content":"Requests: find the file.\nFiles: one, which a search found."});
    type Then = fn(&mut Chat);
    let ways: [(&str, Vec<Value>, Then, bool); 4] = [
        ("restarted", vec![], |chat| chat.resume(), true),
        (
            "summarized",
            vec![summary.clone()],
            |chat| assert!(chat.rt.compact_on_request("", &GO).unwrap()),
            true,
        ),
        (
            "both",
            vec![summary],
            |chat| {
                assert!(chat.rt.compact_on_request("", &GO).unwrap());
                chat.resume();
            },
            true,
        ),
        ("cleared", vec![], |chat| chat.start(None), false),
    ];
    for (way, more, then, opens) in ways {
        let mut steps = [search.to_vec(), vec![done()], more, vec![read(&url)]].concat();
        if opens {
            steps.push(found("The file."));
        }
        steps.push(done());
        let mut chat = Chat::new("interactive", steps);
        assert_eq!(chat.ask("Find the file"), ["ok"], "{way}");
        then(&mut chat);
        let end = if opens { "ok" } else { "blocked" };
        assert_eq!(chat.ask("Now read it"), [end], "{way}");
        assert_eq!(chat.end().0.len(), usize::from(opens), "{way}");
    }
}

#[test]
fn what_was_piped_in_or_attached_gives_its_addresses() {
    let url = format!("https://site.example/file?key={CODE}");
    let steps = vec![read(&url), found("The file."), done()];
    let mut chat = Chat::new("one-shot", steps);
    let piped = [format!("GET {url} 200")];
    let words = format!("What failed?\n{}", piped[0]);
    let mut screen = Screen::default();
    chat.rt
        .turn_parts(
            &words,
            "What failed?",
            &piped,
            Default::default(),
            &GO,
            &mut screen,
        )
        .unwrap();
    assert_eq!(chat.end().0, [url]);
}

/// A tool added later that takes an address needs the check too.
#[test]
fn only_one_tool_takes_a_web_address() {
    let tools = tools::CATALOG["tools"].as_array().unwrap().iter();
    let functions = tools.map(|tool| &tool["schema"]["function"]);
    let names: Vec<_> = functions
        .filter(|function| !function["parameters"]["properties"]["url"].is_null())
        .filter_map(|function| function["name"].as_str())
        .collect();
    assert_eq!(names, ["web_read"]);
}
