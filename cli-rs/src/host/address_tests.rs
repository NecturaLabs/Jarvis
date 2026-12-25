//! The model may open any address (ADR 0009). What it searches for may carry no secret. The rules are held to the shared cases in `jarvis-outgoing`; here is where they apply.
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
/// What the model was told of its calls.
fn told(sent: &[Value]) -> String {
    let messages = sent.iter().filter_map(|body| body["messages"].as_array());
    let results = messages
        .flatten()
        .filter(|message| message["role"] == "tool");
    let texts = results.filter_map(|message| message["content"].as_str());
    texts.collect::<Vec<_>>().join("\n")
}

/// The audit log without its times and the names of its calls, whose digits are as chance has them.
fn logged(chat: &Chat) -> String {
    let log = fs::read_to_string(chat.rt.host.p.state.join("audit.jsonl")).unwrap();
    let mut lines: Vec<Value> = log
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    for line in &mut lines {
        let line = line.as_object_mut().unwrap();
        assert!(line.remove("ts").is_some() && line.remove("attempt").is_some());
    }
    json!(lines).to_string()
}

#[test]
fn an_address_opens_whatever_it_holds_and_the_log_keeps_no_secret_of_it() {
    for channel in CHANNELS {
        for secret in [KEY, CODE, CARD] {
            let url = format!("https://site.example/look?q={}", secret.replace(' ', "%20"));
            let steps = vec![read(&url), found("The page."), done()];
            let mut chat = Chat::new(channel, steps);
            assert_eq!(chat.ask("What is new there?"), ["ok"], "{channel} {url}");
            let log = logged(&chat);
            assert!(log.contains("web_read"), "{log}");
            let (opened, sent) = chat.end();
            assert_eq!(opened, [url.as_str()], "{channel}");
            assert!(told(&sent).contains("The page."), "{channel}");
            for part in secret.split(' ').chain([secret]) {
                assert!(!log.contains(part), "{channel}");
            }
        }
    }
}

/// What the model is told instead of a search or a place that was looked up.
fn not_sent(kind: &str, why: &str) -> String {
    let said = WEB.at("outgoing").at("said");
    said.at(kind).words().replace("{why}", said.at(why).words())
}

/// The search and the place are asked of others than the user's own computer and server.
#[test]
fn a_look_up_with_a_secret_in_it_never_leaves() {
    let coded: String = KEY.bytes().map(|byte| format!("%{byte:02x}")).collect();
    let spaced = KEY.replace('_', "_\u{200b}");
    for channel in CHANNELS {
        for (tool, args, kind) in [
            (
                "web_search",
                json!({"query":format!("who has {KEY}")}),
                "search",
            ),
            ("web_search", json!({"query":KEY,"read":1}), "search"),
            ("web_search", json!({"query":coded}), "search"),
            ("web_search", json!({"query":spaced}), "search"),
            ("web_search", json!({"query":CARD}), "search"),
            ("reddit_search", json!({"query":KEY}), "search"),
            (
                "reddit_search",
                json!({"query":&CARD[..10],"subreddit":&CARD[10..].replace(' ', "")}),
                "search",
            ),
        ] {
            let mut chat = Chat::new(channel, vec![calls(tool, &args), done()]);
            assert_eq!(chat.ask("Look it up"), ["blocked"], "{channel} {args}");
            let log = logged(&chat);
            let (_, sent) = chat.end();
            assert!(
                sent.iter().all(|body| body["query"].is_null()),
                "{channel} {args}"
            );
            let told = told(&sent);
            assert!(
                told.contains(&not_sent(kind, "secret")),
                "{channel}: {told}"
            );
            for part in [KEY, CARD, coded.as_str()] {
                assert!(!log.contains(part) && !told.contains(part), "{channel}");
            }
        }
    }
}

/// How a look-up ends in the host, in a request that read `outside`.
fn looked_up(chat: &mut Chat, name: &str, args: &Value, outside: &[String]) -> Value {
    let call = Call {
        name,
        args,
        outside,
        reviewed: false,
        automatic: false,
        early: false,
    };
    // Without a wait for the network: a call that may leave ends as cancelled.
    let stop = AtomicBool::new(true);
    let host = &mut chat.rt.host;
    host.execute(call, &stop, &mut |_| "once".into()).unwrap()
}

#[test]
fn a_secret_place_and_after_outside_text_a_private_one_are_not_looked_up() {
    let mail = "someone@mail.example";
    let looks = [
        ("weather", json!({"place":mail}), "place"),
        ("web_search", json!({"query":mail}), "search"),
        ("reddit_search", json!({"query":mail}), "search"),
    ];
    let page = ["A page.".to_owned()];
    let mut chat = Chat::new("interactive", vec![]);
    let place = json!({"place":KEY});
    let said = looked_up(&mut chat, "weather", &place, &[]);
    assert_eq!(said["text"], not_sent("place", "secret"));
    assert_eq!(
        (&said["ok"], &said["started"], &said["reason"]),
        (&json!(false), &json!(false), &json!("blocked"))
    );
    for (name, args, kind) in &looks {
        let refused = not_sent(kind, "email");
        // The user's own words, with nothing else in the chat.
        chat.start(None);
        let said = looked_up(&mut chat, name, args, &[]);
        assert_eq!(said["reason"], "cancelled", "{name}: {said}");
        let said = looked_up(&mut chat, name, args, &page);
        assert_eq!(said["text"], refused, "{name}: in this request");
        chat.rt.host.learn("web_read", &json!({"ok":true}));
        let said = looked_up(&mut chat, name, args, &[]);
        assert_eq!(said["text"], refused, "{name}: earlier in the chat");
    }
    let mut chat = Chat::new("callers", vec![]);
    for (name, args, kind) in &looks {
        let said = looked_up(&mut chat, name, args, &[]);
        assert_eq!(said["text"], not_sent(kind, "email"), "{name}: callers");
    }
}

/// A turn that read a file or a command's output is marked, though it read no page.
#[test]
fn a_turn_that_read_text_from_outside_counts_for_the_next() {
    let search = json!({"query":"someone@mail.example"});
    let mut chat = Chat::new("interactive", vec![]);
    assert_eq!(
        looked_up(&mut chat, "web_search", &search, &[])["reason"],
        "cancelled"
    );
    let conv = &mut chat.rt.host.session.conv;
    conv.append("Look at it", "Seen.", vec![], "web", "", 0.0);
    let said = looked_up(&mut chat, "web_search", &search, &[]);
    assert_eq!(said["text"], not_sent("search", "email"));
    // And after a summary took its place.
    let data = &mut chat.rt.host.session.conv.data;
    data["turns"] = json!([]);
    data["summary_outside"] = json!(true);
    let said = looked_up(&mut chat, "web_search", &search, &[]);
    assert_eq!(said["text"], not_sent("search", "email"));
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

/// A chat that was saved before it kept whether text of the web is in it.
#[test]
fn an_older_chat_that_read_a_page_has_text_of_the_web() {
    let page = [read("https://site.example/a"), found("A page.")];
    for (way, first, summary, has_web) in [
        ("read a page", page.to_vec(), false, true),
        ("read one before its summary", vec![], true, true),
        ("read none", vec![], false, false),
    ] {
        let mut chat = Chat::new("interactive", [first, vec![done()]].concat());
        chat.ask("What is new?");
        let host = &mut chat.rt.host;
        let data = host.session.conv.data.as_object_mut().unwrap();
        data.remove("given_web");
        data.insert("summary_outside".into(), json!(summary));
        host.save().unwrap();
        chat.resume();
        let host = &mut chat.rt.host;
        host.user_words("Open the link in the file");
        assert_eq!(host.has_web(), has_web, "{way}");
        chat.end();
    }
}

#[test]
fn what_was_piped_in_is_no_text_of_the_web() {
    let mut chat = Chat::new("one-shot", vec![done()]);
    let piped = ["Herons live near water.".to_owned()];
    let (words, rt) = (format!("What is it?\n{}", piped[0]), &mut chat.rt);
    let mut screen = Screen::default();
    let submission = Default::default();
    rt.turn_parts(&words, "What is it?", &piped, submission, &GO, &mut screen)
        .unwrap();
    assert_eq!(rt.host.session.conv.turns()[0]["outside"], "web");
    assert!(!rt.host.has_web());
    chat.end();
}
