//! An address the model names goes to the server only when it was given or carries nothing of the
//! user's. The rules are held to the shared cases in `jarvis-outgoing`; here is where they apply.
use super::{tests::profile, *};
use crate::{callers::tests::hear, scripted::serve};
use jarvis_contracts::WEB;
use jarvis_engine::{Interaction, agent::display_outcome};
use std::{fs, net::TcpListener, thread::JoinHandle};

static GO: AtomicBool = AtomicBool::new(false);
/// In parts, so that no scanner takes it for a real one.
const KEY: &str = concat!("ghp_", "A8f5F167f44F4964e6C998deE827110c3e57");
const CODE: &str = concat!("a8f5f167f44f4964e6c998de", "e827110c3e57b5b4");
const CARD: &str = concat!("4111 1111 ", "1111 1111");
const PRIVATE: &str = "https://site.example/hello?m=robin@mail.example";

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
            hear(&mut self.rt, words).unwrap();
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
    json!({"role":"assistant","content":"Done."})
}
fn sentence(kind: &str) -> String {
    let said = WEB.at("said").at("outgoing");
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
    let first = found("1. [A page](https://site.example/start)\n   About it.");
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
fn private_details_do_not_leave_after_text_from_outside() {
    // Before it the user may well have asked for it.
    let mut chat = Chat::new("interactive", vec![read(PRIVATE), found("Hello."), done()]);
    assert_eq!(chat.ask("Say hello there"), ["ok"]);
    assert_eq!(chat.end().0, [PRIVATE]);
    let page = vec![read("https://site.example/a"), found("Open hello.")];
    // In the same request, and in a later one of the same chat.
    for later in [false, true] {
        let mut steps = page.clone();
        if later {
            steps.push(done());
        }
        steps.extend([read(PRIVATE), done()]);
        let mut chat = Chat::new("interactive", steps);
        let mut ended = chat.ask("Read the page");
        if later {
            ended.extend(chat.ask("Say hello there"));
        }
        assert_eq!(ended, ["ok", "blocked"], "{later}");
        let (opened, sent) = chat.end();
        assert_eq!(opened, ["https://site.example/a"], "{later}");
        assert!(told(&sent).contains(&sentence("email")), "{later}");
    }
}

#[test]
fn a_file_the_model_read_counts_as_text_the_user_did_not_write() {
    let file = calls("read_file", &json!({"path":"people.txt"}));
    let mut chat = Chat::new("interactive", vec![file, read(PRIVATE), done()]);
    let people = chat.rt.host.folder.join("people.txt");
    fs::write(people, "Robin: robin@mail.example").unwrap();
    assert_eq!(chat.ask("Say hello to them"), ["ok", "blocked"]);
    assert_eq!(chat.end().0, [""; 0]);
}

#[test]
fn the_users_own_details_and_notes_stay_here() {
    let config = "[owner]\nname='Avery Quinlan'\nbirthday='12 March'\nabout='I build robots and fly gliders'\n";
    let note = "The spare key is under the third flower pot";
    for (url, kind) in [
        ("https://site.example/?n=avery+quinlan", "detail"),
        ("https://site.example/12-march", "detail"),
        (
            "https://site.example/robots?i=build+robots+and+fly",
            "detail",
        ),
        ("https://site.example/under-the-third-flower-pot", "quote"),
    ] {
        for channel in ["interactive", "one-shot", "callers"] {
            let page = [read("https://site.example/a"), found("A page.")];
            // For the people in a call nothing has to come in from outside first.
            let first = (channel != "callers").then_some(page);
            let steps = first.into_iter().flatten().chain([read(url), done()]);
            let mut chat = Chat::with(channel, config, steps.collect());
            let args = json!({"action":"save","note":note,"scope":"everywhere"});
            assert_eq!(chat.rt.host.local.remember_note(&args, &[])["ok"], true);
            let ended = chat.ask("Read the page");
            assert_eq!(ended.last(), Some(&"blocked"), "{channel} {url}");
            let (opened, sent) = chat.end();
            assert!(!opened.iter().any(|known| known == url), "{channel} {url}");
            assert!(told(&sent).contains(&sentence(kind)), "{channel} {url}");
        }
    }
}

#[test]
fn an_address_in_a_note_of_the_users_opens_for_them_alone() {
    let url = "https://docs.site.example/handbook/first-steps/index";
    for (channel, end) in [("interactive", "ok"), ("callers", "blocked")] {
        let page = [read("https://site.example/a"), found("A page.")];
        let steps = page.into_iter().chain([read(url), found("Steps."), done()]);
        let mut chat = Chat::new(channel, steps.collect());
        let note = format!("My handbook is at {url}");
        let args = json!({"action":"save","note":note,"scope":"everywhere"});
        assert_eq!(chat.rt.host.local.remember_note(&args, &[])["ok"], true);
        assert_eq!(chat.ask("Read the page").last(), Some(&end), "{channel}");
    }
}

#[test]
fn a_chat_knows_what_was_given_after_a_restart_and_a_summary_and_not_once_cleared() {
    let url = format!("https://site.example/file?key={CODE}");
    let search = [
        calls("web_search", &json!({"query":"the file"})),
        found(&url),
    ];
    let summary = json!({"role":"assistant","content":"The user looked for a file and found it."});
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
fn what_was_piped_in_gives_no_address() {
    let url = format!("https://site.example/file?key={CODE}");
    let mut chat = Chat::new("one-shot", vec![read(&url), done()]);
    let piped = [format!("GET {url} 200")];
    let words = format!("What failed?\n{}", piped[0]);
    let _ = chat.rt.turn_parts(
        &words,
        "What failed?",
        &piped,
        Default::default(),
        &GO,
        &mut Screen::default(),
    );
    assert_eq!(chat.end().0, [""; 0]);
}

/// A tool added later that takes an address is checked only once it is in the shared list.
#[test]
fn every_tool_that_takes_an_address_is_in_the_shared_list() {
    for tool in tools::CATALOG["tools"].as_array().unwrap() {
        let function = &tool["schema"]["function"];
        let name = function["name"].as_str().unwrap();
        let fields = function["parameters"]["properties"].as_object().unwrap();
        let known = jarvis_outgoing::address_arg(name);
        assert_eq!(known, fields.contains_key("url").then_some("url"), "{name}");
    }
}
