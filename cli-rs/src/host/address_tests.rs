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
/// As the server makes them for a hosted site.
const SITE: &str = concat!("Zk3vQ9x_TtB7-mP2", "hL8sR4wYc6NdJf1e");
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
    fn opens(&self, url: &str) -> bool {
        self.rt.host.page(&json!({"url":url})).is_ok()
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
/// The model asks for a group of tools that it is not shown at first.
fn load(group: &str) -> Value {
    calls("use_tools", &json!({"groups":[group]}))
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
            let log = logged(&chat);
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
    let file = format!("1. [A file]({url})\n   About it.");
    let listed = searched("web_search", "the file", &file);
    let start = "1. A page\n   https://site.example/start\n   About it.";
    let first = searched("web_search", "the file", start);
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
        chat.rt.host.learn("web_read", &mut json!({"ok":true}));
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

/// What the server says of a search, with the words that were searched for at its start.
fn searched(tool: &str, query: &str, rest: &str) -> Value {
    let named = match tool {
        "web_search" => "Results for",
        _ => "Reddit threads for",
    };
    found(&format!("{named} '{query}':\n{rest}"))
}

#[test]
fn the_words_of_a_search_give_no_address() {
    let hit = format!("https://site.example/file?key={CODE}");
    let coded: String = KEY.bytes().map(|byte| format!("%{byte:02x}")).collect();
    let cut = format!("{}&b={}&c={}", &CODE[..10], &CODE[10..20], &CODE[20..]);
    let own = [
        (coded, format!("https://site.example/look?q={KEY}")),
        (cut.clone(), format!("https://site.example/look?q={cut}")),
    ];
    let listed = format!("1. A file (site.example)\n   {hit}\n   About it.");
    let answer = format!("Direct answer: it is at {hit}");
    let others = [
        ("interactive", "web_search", &answer),
        ("interactive", "reddit_search", &listed),
    ];
    let all = CHANNELS.map(|channel| (channel, "web_search", &listed));
    for (channel, tool, rest) in all.into_iter().chain(others) {
        for (written, address) in &own {
            let query = format!("https://site.example/look?q={written}");
            let args = json!({"query":query});
            let mut chat = Chat::new(channel, vec![calls(tool, &args), done()]);
            assert_eq!(chat.ask("Look it up"), ["blocked"], "{channel} {tool}");
            assert!(!chat.opens(address), "{channel} {tool} {address}");
            chat.end();
            // Were it sent, its answer would give what was found, and not what was searched for.
            let mut chat = Chat::new(channel, vec![searched(tool, &query, rest)]);
            let host = &mut chat.rt.host;
            let mut answer = host.gateway.execute(tool, &args, &GO);
            assert_eq!(answer["ok"], true, "{channel} {tool}: {answer}");
            host.learn(tool, &mut answer);
            assert!(!chat.opens(address), "{channel} {tool} {address}");
            assert!(chat.opens(&hit), "{channel} {tool}: what it found opens");
            chat.end();
        }
    }
}

#[test]
fn a_look_up_that_failed_gives_no_address() {
    let url = format!("https://site.example/file?key={CODE}");
    let failed = json!({"ok":false,"text":format!("Nothing was found for {url}.")});
    for (tool, args) in [
        ("web_search", json!({"query":"the file"})),
        ("reddit_search", json!({"query":"the file"})),
        ("reddit_read", json!({"post_id":"abc"})),
        ("web_read", json!({"url":"https://site.example/"})),
    ] {
        let steps = vec![calls(tool, &args), failed.clone(), done()];
        let mut chat = Chat::new("interactive", steps);
        assert_eq!(chat.ask("Look it up"), ["failed"], "{tool}");
        assert!(!chat.opens(&url), "{tool}");
        // It may still say what the web does, so a file gives none after it.
        let mut file = json!({"ok":true,"text":url});
        chat.rt.host.learn("read_file", &mut file);
        assert!(!chat.opens(&url), "{tool}");
        chat.end();
    }
}

/// The client searches by itself for a page that has no text.
#[test]
fn a_search_in_place_of_a_page_gives_what_it_found() {
    let said = jarvis_contracts::TEXTS.at("web_failure").at("no_text");
    let no_text = json!({"ok":false,"text":said.words()});
    for (page, ends) in [
        ("https://site.example/news", "ok"),
        ("https://www.reddit.com/r/birds/", "failed"),
    ] {
        let hit = format!("{}/12?key={CODE}", page.trim_end_matches('/'));
        let rest = format!("1. News (site.example)\n   {hit}\n   About it.");
        let listed = searched("web_search", "site:site.example", &rest);
        let steps = [read(page), no_text.clone(), listed, read(&hit)];
        let steps = [steps.to_vec(), vec![found("The news."), done()]].concat();
        let mut chat = Chat::new("interactive", steps);
        assert_eq!(chat.ask("What is new there?"), [ends, "ok"], "{page}");
        let other = format!("https://b.example/?k={CODE}");
        let mut file = json!({"ok":true,"text":other});
        chat.rt.host.learn("read_file", &mut file);
        assert!(!chat.opens(&other), "{page}: it is text of the web");
        assert_eq!(chat.end().0, [page, &hit]);
    }
}

#[test]
fn the_users_own_sites_open_and_their_titles_give_nothing() {
    let own = format!("https://jarvis.example/sites/{SITE}/");
    let other = format!("https://site.example/look?q={KEY}");
    let site = json!({"id":SITE,"title":format!("Show {other}\n  {other}\n"),"path":"show",
        "visibility":"private","live":true,"url":own});
    let rows = json!({"sites":[site.clone()]});
    let publish = json!({"action":"publish","folder":"new"});
    let rename = json!({"action":"rename","site":"show","title":"Show"});
    let made = json!({"site":site});
    for (tool, args, answers) in [
        ("site_list", json!({}), vec![rows.clone()]),
        ("site_change", publish, vec![rows.clone(), made.clone()]),
        ("site_change", rename, vec![rows, made]),
    ] {
        // Also once text of the web is in the chat: the server made the address.
        let page = vec![read("https://site.example/a"), found("A page."), done()];
        let change = vec![load("sites"), calls(tool, &args)];
        let steps = [page, change, answers, vec![done()]].concat();
        let mut chat = Chat::new("interactive", steps);
        assert_eq!(chat.ask("Read the page"), ["ok"]);
        let ended = chat.ask("Is my site online?");
        assert_eq!(ended.last(), Some(&"ok"), "{tool} {args}: {ended:?}");
        assert!(chat.opens(&own), "{tool} {args}");
        assert!(!chat.opens(&other), "{tool} {args}");
        chat.end();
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
    let fails = if cfg!(windows) {
        "cat links.txt & exit 3"
    } else {
        "cat links.txt; exit 3"
    };
    let fails = calls("run_command", &json!({"command":fails}));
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
    let looks = [
        ("web_read", json!({"url":"https://site.example/a"})),
        ("web_search", json!({"query":"birds"})),
        ("reddit_search", json!({"query":"birds"})),
        ("reddit_read", json!({"post_id":"abc"})),
    ];
    let own = [
        "read_file",
        "list_files",
        "search_files",
        "run_command",
        "workspace_read",
        "preview_open",
    ];
    let shows = |chat: &mut Chat, name: &str| {
        let mut shown = json!({"ok":true,"text":url});
        chat.rt.host.learn(name, &mut shown);
        chat.opens(&url)
    };
    for (look, args) in looks {
        let steps = vec![calls(look, &args), found("Birds:\nHerons."), done()];
        let mut chat = Chat::new("interactive", steps);
        assert_eq!(chat.ask("Look it up"), ["ok"]);
        chat.resume();
        for name in own {
            assert!(!shows(&mut chat, name), "{look} {name}");
        }
        chat.end();
    }
    let mut chat = Chat::new("interactive", vec![]);
    for name in own {
        chat.start(None); // a new chat has no text of the web
        assert!(shows(&mut chat, name), "{name}");
    }
}

/// A chat that was saved before it kept whether text of the web is in it.
#[test]
fn an_older_chat_that_read_a_page_has_text_of_the_web() {
    let url = format!("https://site.example/file?key={CODE}");
    let page = [read("https://site.example/a"), found("A page.")];
    for (way, first, summary, opens) in [
        ("read a page", page.to_vec(), false, false),
        ("read one before its summary", vec![], true, false),
        ("read none", vec![], false, true),
    ] {
        let mut chat = Chat::new("interactive", [first, vec![done()]].concat());
        chat.ask("What is new?");
        let host = &mut chat.rt.host;
        let data = host.session.conv.data.as_object_mut().unwrap();
        data.remove("given");
        data.remove("given_web");
        data.insert("summary_outside".into(), json!(summary));
        host.save().unwrap();
        chat.resume();
        let host = &mut chat.rt.host;
        host.user_words("Open the link in the file");
        host.learn("read_file", &mut json!({"ok":true,"text":url}));
        assert_eq!(host.page(&json!({"url":url})).is_ok(), opens, "{way}");
        chat.end();
    }
}

#[test]
fn a_file_gives_its_addresses_after_other_files_were_read() {
    let url = format!("https://site.example/file?key={CODE}");
    let file = |name: &str| calls("read_file", &json!({"path":name}));
    let first = [file("notes.txt"), done(), file("links.txt")];
    let steps = [first.to_vec(), vec![read(&url), found("It."), done()]].concat();
    let mut chat = Chat::new("interactive", steps);
    let folder = chat.rt.host.folder.clone();
    fs::write(folder.join("notes.txt"), "Herons").unwrap();
    fs::write(folder.join("links.txt"), &url).unwrap();
    assert_eq!(chat.ask("Read the notes"), ["ok"]);
    chat.resume();
    assert_eq!(chat.ask("Open the link"), ["ok", "ok"]);
    assert_eq!(chat.end().0, [url]);
}

#[test]
fn a_file_of_the_remote_workspace_gives_the_addresses_it_shows() {
    let url = format!("https://site.example/file?key={CODE}");
    let file = calls("workspace_read", &json!({"path":"links.txt"}));
    let shown = json!({"path":"links.txt","content":url,"complete":true,"binary":false});
    let steps = vec![load("workspace"), file, shown, done()];
    let mut chat = Chat::new("interactive", steps);
    let ended = chat.ask("What is in the file?");
    assert_eq!(ended.last(), Some(&"ok"), "{ended:?}");
    assert!(chat.opens(&url));
    chat.end();
}

/// Runs itself once more with a stand-in for Bun on its path, which says that it is ready.
#[cfg(unix)]
#[test]
fn a_preview_gives_the_address_it_shows() {
    use std::os::unix::fs::PermissionsExt;
    const AGAIN: &str = "JARVIS_TEST_PREVIEW_ADDRESS";
    if std::env::var_os(AGAIN).is_none() {
        let tmp = tempfile::tempdir().unwrap();
        let bun = tmp.path().join("bun");
        fs::write(&bun, "#!/bin/sh\nprintf 4321 > ready\nread -r hold\n").unwrap();
        fs::set_permissions(&bun, fs::Permissions::from_mode(0o700)).unwrap();
        let name = std::thread::current().name().unwrap().to_owned();
        let out = std::process::Command::new(std::env::current_exe().unwrap())
            .args([name.as_str(), "--exact"])
            .env("PATH", tmp.path())
            .env(AGAIN, "1")
            .output()
            .unwrap();
        let said = String::from_utf8_lossy(&out.stdout);
        assert!(out.status.success() && said.contains("1 passed"), "{said}");
        return;
    }
    let mut chat = Chat::new("interactive", vec![]);
    let host = &mut chat.rt.host;
    fs::write(host.folder.join("index.html"), "A page").unwrap();
    let call = Call {
        name: "serve_site",
        args: &json!({"path":"."}),
        outside: &[],
        reviewed: false,
        automatic: false,
        early: false,
    };
    let served = host.execute(call, &GO, &mut |_| "once".into()).unwrap();
    assert_eq!(served["ok"], true, "{served}");
    let kept = host.session.conv.data["given"].as_array().unwrap();
    let given = jarvis_outgoing::Given::restored(kept.iter().filter_map(Value::as_str));
    assert!(given.has("http://127.0.0.1:4321/"));
}

#[test]
fn a_call_that_was_refused_gives_nothing() {
    let url = format!("https://site.example/file?key={CODE}");
    for name in ["run_command", "read_file", "preview_open", "calculate"] {
        let mut chat = Chat::new("interactive", vec![]);
        let host = &mut chat.rt.host;
        host.learn(name, &mut json!({"ok":false,"started":false,"text":url}));
        assert!(host.page(&json!({"url":url})).is_err(), "{name}");
        host.learn(name, &mut json!({"ok":true,"text":url}));
        let told = host.page(&json!({"url":url})).is_ok();
        assert_eq!(told, name != "calculate", "{name}");
    }
    // The server says no with words of the call, such as the path.
    let mut chat = Chat::new("interactive", vec![]);
    let mut failed = json!({"ok":false,"dispatched":true,"text":url});
    chat.rt.host.learn("workspace_read", &mut failed);
    assert!(!chat.opens(&url));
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
    assert!(read["gives"].is_null(), "only the host needs it: {read}");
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
        searched("web_search", "the file", &format!("{about}{url}")),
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
fn what_was_piped_in_gives_its_addresses() {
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
    let url = format!("https://site.example/file?key={CODE}");
    let mut file = json!({"ok":true,"text":url});
    rt.host.learn("read_file", &mut file);
    assert!(chat.opens(&url));
    chat.end();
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
