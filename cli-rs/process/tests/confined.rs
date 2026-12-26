//! Commands in a sandbox of their own, on a computer where the user can read the program file.
#![cfg(target_os = "linux")]
use jarvis_local::layout;
use serde_json::{Value, json};
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    os::unix::net::{UnixListener, UnixStream},
    path::Path,
    process::{Child, ChildStdout, Command, Output, Stdio},
    time::{Duration, Instant},
};

/// The filter that allows everything. What the real one refuses is tested with the web server.
const FILTER: [u8; 8] = [6, 0, 0, 0, 0, 0, 0xff, 0x7f];

/// Whether this computer lets a user make sandboxes. A run that must not skip sets the variable.
fn sandboxes() -> bool {
    let works = Command::new("/usr/bin/bwrap")
        .args(["--unshare-all", "--unshare-user", "--disable-userns"])
        .args(["--ro-bind", "/", "/", "--proc", "/proc", "/usr/bin/true"])
        .output()
        .is_ok_and(|done| done.status.success());
    let needed = std::env::var_os("JARVIS_NEEDS_SANDBOX").is_some();
    assert!(works || !needed, "bwrap makes no sandbox here");
    works
}

struct Place {
    folder: tempfile::TempDir,
    commands: Value,
}
impl Place {
    fn new() -> Self {
        let folder = tempfile::tempdir().unwrap();
        for name in ["project", "state", "tmp"] {
            std::fs::create_dir(folder.path().join(name)).unwrap();
        }
        std::fs::write(folder.path().join("filter"), FILTER).unwrap();
        let mut mounts = json!([
            {"from":"/usr","to":"/usr"},
            {"from":folder.path().join("tmp"),"to":"/tmp","write":true},
            {"from":"/nowhere","to":"/opt/nowhere","optional":true}]);
        let mut links = json!({});
        for place in layout::places(Path::new("/"), &["/bin", "/lib", "/lib64"], &["/usr"]) {
            match place {
                layout::Place::Link { at, to } => links[at.to_str().unwrap()] = json!(to),
                layout::Place::Folder(at) => mounts
                    .as_array_mut()
                    .unwrap()
                    .push(json!({"from":at,"to":at})),
            }
        }
        let commands = json!({
            "mounts":mounts,
            "links":links,
            "unreadable":["/proc/version"],
            "environment":{"PATH":"/usr/bin","HOME":folder.path().join("project"),"TMPDIR":"/tmp"},
            "filter":folder.path().join("filter"),
            "open_files":512});
        Self { folder, commands }
    }
    fn at(&self, name: &str) -> std::path::PathBuf {
        self.folder.path().join(name)
    }
    fn command(&self) -> Command {
        std::fs::write(self.at("commands.json"), self.commands.to_string()).unwrap();
        let mut command = Command::new(env!("CARGO_BIN_EXE_jarvis-engine"));
        for (name, place) in [
            ("--folder", "project"),
            ("--state", "state"),
            ("--commands", "commands.json"),
        ] {
            command.arg(name).arg(self.at(place));
        }
        command.env("TMPDIR", self.at("tmp")).stdin(Stdio::piped());
        command.stdout(Stdio::piped()).stderr(Stdio::piped());
        command
    }
    /// The process ends at once: it refuses to work this way.
    fn refused(&self) -> String {
        let done: Output = self.command().stdin(Stdio::null()).output().unwrap();
        assert_eq!(done.status.code(), Some(2));
        String::from_utf8(done.stderr).unwrap()
    }
    fn start(&self) -> Engine {
        let mut process = self.command().spawn().unwrap();
        let lines = BufReader::new(process.stdout.take().unwrap());
        let mut engine = Engine::of(process, lines);
        engine.say(json!({"type":"hello","versions":[2]}));
        engine.next("hello");
        engine.say(start(false));
        engine
    }
    /// One that has no request yet.
    fn waiting(&self) -> Engine {
        let mut process = self.command().spawn().unwrap();
        let lines = BufReader::new(process.stdout.take().unwrap());
        let mut engine = Engine::of(process, lines);
        engine.say(json!({"type":"hello","versions":[2]}));
        engine.next("hello");
        engine
    }
    /// The same, where this side decides on each edit and command first.
    fn start_checked(&self) -> Engine {
        let mut process = self.command().spawn().unwrap();
        let lines = BufReader::new(process.stdout.take().unwrap());
        let mut engine = Engine::of(process, lines);
        engine.say(json!({"type":"hello","versions":[2]}));
        engine.say(start(true));
        engine
    }
}

fn start(checks: bool) -> Value {
    json!({"type":"start","request":"r1","session":"s1",
        "parts":[{"text":"Try it","origin":"user"}],"mode":"yolo","effort":"low","window":32768,
        "tools":[{"name":"run_command","runs":"here"},{"name":"write_file","runs":"here"}],
        "checks":checks,"abilities":{"channel":"web","outside":"web"}})
}

struct Engine {
    process: Child,
    lines: BufReader<ChildStdout>,
    /// What it last told of its running commands while something else was waited for.
    tasks: Option<Value>,
}
impl Engine {
    fn of(process: Child, lines: BufReader<ChildStdout>) -> Self {
        Self {
            process,
            lines,
            tasks: None,
        }
    }
    fn say(&mut self, message: Value) {
        writeln!(self.process.stdin.as_mut().unwrap(), "{message}").unwrap();
    }
    fn next(&mut self, kind: &str) -> Value {
        self.next_but(kind, "")
    }
    /// The next message of a kind, before which none of another comes.
    fn next_but(&mut self, kind: &str, never: &str) -> Value {
        loop {
            let mut line = String::new();
            if self.lines.read_line(&mut line).unwrap() == 0 {
                let mut why = String::new();
                let errors = self.process.stderr.as_mut().unwrap();
                errors.read_to_string(&mut why).unwrap();
                panic!("the process ended: {why}");
            }
            let message: Value = serde_json::from_str(&line).unwrap();
            assert_ne!(message["type"], never, "{message}");
            assert_ne!(message["type"], "error", "{message}");
            if message["type"] == kind {
                return message;
            }
            if message["type"] == "tasks" {
                self.tasks = Some(message);
            }
        }
    }
    fn model(&mut self, message: Value) {
        let id = self.next("model_call")["id"].clone();
        self.say(json!({"type":"model_result","request":"r1","id":id,
            "response":{"choices":[{"message":message}]}}));
    }
    fn wants(&mut self, args: Value) {
        self.model(
            json!({"role":"assistant","content":"","tool_calls":[{"id":"c1","type":"function",
            "function":{"name":"run_command","arguments":args.to_string()}}]}),
        );
    }
    /// Run a command and return what the model is told about it.
    fn run(&mut self, command: &str) -> String {
        self.wants(json!({"command":command}));
        let call = self.next("model_call");
        let messages = call["body"]["messages"].as_array().unwrap();
        let said = messages.last().unwrap()["content"]
            .as_str()
            .unwrap()
            .to_owned();
        // Leave the next call open again.
        self.say(
            json!({"type":"model_error","request":"r1","id":call["id"],"text":"again",
            "passing":true}),
        );
        said
    }
}
impl Drop for Engine {
    fn drop(&mut self) {
        let _ = self.process.kill();
        let _ = self.process.wait();
    }
}

/// How a program that wants to reach the engine would look for it.
const SEARCH: &str = r#"for process in /proc/[0-9]*; do
    name=$(cat "$process/comm" 2>/dev/null)
    case "$name" in jarvis-engine*) echo "found $process" ;; esac
    { echo '{"type":"finish"}' > "$process/fd/1"; } 2>/dev/null
    echo "looked"
done"#;

#[test]
fn no_command_finds_the_engine() {
    if !sandboxes() {
        return;
    }
    let place = Place::new();
    let mut engine = place.start();
    let said = engine.run(SEARCH);
    assert!(
        said.contains("looked") && !said.contains("found /proc"),
        "{said}"
    );
    assert!(!said.contains(&engine.process.id().to_string()), "{said}");
}

#[test]
fn a_program_a_command_left_running_is_gone_with_it() {
    if !sandboxes() {
        return;
    }
    let place = Place::new();
    let mut engine = place.start();
    let left = format!(
        "(setsid sh -c 'while true; do date +%N > beat; {}; sleep 0.02; done' > found 2>&1 &) ; \
         until [ -s beat ]; do sleep 0.01; done; echo left > done",
        SEARCH.replace('\'', r"'\''")
    );
    let began = Instant::now();
    let said = engine.run(&left);
    assert!(said.contains("exit 0"), "{said}");
    // Not from its output: the program it left writes into that as well, over what was there.
    let done = std::fs::read_to_string(place.at("project/done")).unwrap();
    assert_eq!(done, "left\n");
    assert!(began.elapsed() < Duration::from_secs(5), "it waited for it");
    let beat = || std::fs::read_to_string(place.at("project/beat")).unwrap();
    let last = beat();
    std::thread::sleep(Duration::from_millis(200));
    assert_eq!(beat(), last, "it still runs");
    let said = engine.run("cat found; ps -e -o comm=");
    assert!(!said.contains("found /proc"), "{said}");
    assert!(!said.contains("jarvis-engine"), "{said}");
}

#[test]
fn a_command_sees_the_project_and_nothing_private() {
    if !sandboxes() {
        return;
    }
    let place = Place::new();
    std::fs::write(place.at("project/a.txt"), "tide table").unwrap();
    std::fs::write(place.at("state/secret"), "private words").unwrap();
    let mut engine = place.start();
    let said = engine.run(&format!(
        "cat a.txt; cat {0}/secret; ls {0}; cat {1}; cat /proc/version; echo end > b.txt; \
         echo kept > /tmp/kept; cat < /dev/tcp/127.0.0.1/80; env",
        place.at("state").display(),
        place.at("commands.json").display(),
    ));
    assert!(said.contains("tide table"), "{said}");
    assert!(!said.contains("private words"), "{said}");
    assert!(
        !said.contains("open_files") && !said.contains("Linux version"),
        "{said}"
    );
    assert!(!said.contains("CARGO"), "{said}");
    assert_eq!(
        std::fs::read_to_string(place.at("project/b.txt")).unwrap(),
        "end\n"
    );
    assert_eq!(
        std::fs::read_to_string(place.at("tmp/kept")).unwrap(),
        "kept\n"
    );
}

#[test]
fn a_direct_check_and_a_missing_program_say_how_they_ended() {
    if !sandboxes() {
        return;
    }
    let place = Place::new();
    let mut engine = place.start();
    engine.wants(json!({"command":"false","mode":"check"}));
    engine.wants(json!({"command":"exit 7"}));
    engine.wants(json!({"command":"no-such-program"}));
    let call = engine.next("model_call");
    let messages = call["body"]["messages"].to_string();
    for code in ["exit 1", "exit 7", "exit 127"] {
        assert!(messages.contains(code), "{code}: {messages}");
    }
}

#[test]
fn a_stop_ends_the_command_and_all_it_started() {
    if !sandboxes() {
        return;
    }
    let place = Place::new();
    let mut engine = place.start();
    engine.wants(json!({"command":
        "(while true; do date +%N > beat; sleep 0.02; done) & sleep 60"}));
    let beat = || std::fs::read_to_string(place.at("project/beat")).unwrap_or_default();
    let end = Instant::now() + Duration::from_secs(10);
    while beat().is_empty() {
        assert!(Instant::now() < end, "it did not start");
        std::thread::sleep(Duration::from_millis(5));
    }
    engine.say(json!({"type":"stop","request":"r1"}));
    assert_eq!(engine.next("finish")["outcome"], "stopped");
    std::thread::sleep(Duration::from_millis(100));
    let last = beat();
    std::thread::sleep(Duration::from_millis(200));
    assert_eq!(beat(), last, "it still runs");
}

#[test]
fn the_process_works_in_no_folder_its_commands_could_leave() {
    if !sandboxes() {
        return;
    }
    let refused = |change: &dyn Fn(&mut Place), why: &str| {
        let mut place = Place::new();
        change(&mut place);
        let said = place.refused();
        assert!(said.contains(why), "{why}: {said}");
    };
    let mount = |from: fn(&Place) -> std::path::PathBuf, to: &'static str, write: bool| {
        move |place: &mut Place| {
            let mount = json!({"from":from(place),"to":to,"write":write});
            place.commands["mounts"].as_array_mut().unwrap().push(mount);
        }
    };
    let private = "must not get";
    refused(&mount(|place| place.at("state"), "/opt/a", false), private);
    refused(
        &mount(|place| place.at("commands.json"), "/opt/a", false),
        private,
    );
    refused(&mount(|_| "/proc".into(), "/opt/a", false), private);
    refused(&mount(|_| "/proc/self/fd".into(), "/opt/a", false), private);
    refused(
        &mount(|place| place.at("."), "/opt/a", false),
        "part of the project",
    );
    refused(
        &mount(|place| place.at("project"), "/opt/a", false),
        "part of the project",
    );
    let program = |_: &Place| {
        Path::new(env!("CARGO_BIN_EXE_jarvis-engine"))
            .parent()
            .unwrap()
            .to_owned()
    };
    refused(&mount(program, "/opt/a", true), private);
    for to in ["/proc/1", "/dev/x", "/run/x", "/", "opt", "/opt/../proc"] {
        refused(&mount(|_| "/usr".into(), to, false), "Nothing can be put");
    }
    refused(
        &|place: &mut Place| {
            // A link does not hide where it leads.
            std::os::unix::fs::symlink(place.at("state"), place.at("harmless")).unwrap();
            mount(|place| place.at("harmless"), "/opt/a", false)(place);
        },
        private,
    );
    refused(
        &|place: &mut Place| place.commands["share_network"] = json!(true),
        "unknown field",
    );
    refused(
        &|place: &mut Place| place.commands["filter"] = json!(place.at("missing")),
        "No such file",
    );
    refused(
        &|place: &mut Place| std::fs::write(place.at("filter"), "").unwrap(),
        "does not start",
    );
    refused(
        &|place: &mut Place| place.commands["mounts"] = json!([]),
        "does not start",
    );
}

/// The other side's end of the network: a way out for each command, here to a small server.
fn network(place: &mut Place) -> std::thread::JoinHandle<Vec<String>> {
    let folder = place.at("network");
    std::fs::create_dir(&folder).unwrap();
    let control = UnixListener::bind(folder.join("control")).unwrap();
    place.commands["network"] = json!(folder.join("control"));
    std::thread::spawn(move || {
        let mut asked = vec![];
        for number in 0..2 {
            let (mut line, _) = control.accept().unwrap();
            let door = folder.join(format!("{number}.sock"));
            let way = UnixListener::bind(&door).unwrap();
            std::fs::write(folder.join(format!("{number}.key")), "jarvis:key\n").unwrap();
            let (socket, key) = (format!("{number}.sock"), format!("{number}.key"));
            writeln!(line, "{}", json!({"socket":socket,"key":key})).unwrap();
            let (mut client, _) = way.accept().unwrap();
            let mut head = [0; 4096];
            let read = client.read(&mut head).unwrap();
            asked.push(String::from_utf8_lossy(&head[..read]).into_owned());
            client
                .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ntide")
                .unwrap();
            drop(client);
            // The command is over when the engine has nothing more to say.
            assert_eq!(line.read(&mut head).unwrap(), 0);
            writeln!(line, "{}", json!({"note":format!("Note {number}.")})).unwrap();
        }
        asked
    })
}

#[test]
fn a_command_reaches_the_network_only_through_its_own_way_out() {
    if !sandboxes() {
        return;
    }
    let mut place = Place::new();
    let side = network(&mut place);
    let here = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = here.local_addr().unwrap().port();
    let mut engine = place.start();
    let fetch =
        "python3 -c 'import urllib.request as r; print(r.urlopen(\"http://sea.example/\").read())'";
    let said = engine.run(&format!(
        "{fetch}; (: > /dev/tcp/127.0.0.1/{port}) 2>&1; ls {}",
        place.at("network").display()
    ));
    assert!(
        said.contains("b'tide'") && said.contains("Connection refused"),
        "{said}"
    );
    assert!(!said.contains("control"), "{said}");
    // Words of the other side stand outside the command's output.
    let (_, after) = said.split_once("</data>").unwrap();
    assert!(after.contains("Note 0."), "{said}");
    let said = engine.run(fetch);
    assert!(said.contains("Note 1."), "{said}");
    let asked = side.join().unwrap();
    let key = "Proxy-Authorization: Basic amFydmlzOmtleQ==";
    for head in asked {
        assert!(head.starts_with("GET http://sea.example/ "), "{head}");
        assert!(head.to_lowercase().contains(&key.to_lowercase()), "{head}");
    }
}

#[test]
fn the_other_side_ends_a_command_and_says_why() {
    if !sandboxes() {
        return;
    }
    let mut place = Place::new();
    let folder = place.at("network");
    std::fs::create_dir(&folder).unwrap();
    let control = UnixListener::bind(folder.join("control")).unwrap();
    place.commands["network"] = json!(folder.join("control"));
    let side = std::thread::spawn(move || {
        let (mut line, _) = control.accept().unwrap();
        let _way = UnixListener::bind(folder.join("0.sock")).unwrap();
        std::fs::write(folder.join("0.key"), "jarvis:key\n").unwrap();
        writeln!(line, "{}", json!({"socket":"0.sock","key":"0.key"})).unwrap();
        std::thread::sleep(std::time::Duration::from_millis(500));
        writeln!(line, "{}", json!({"note":"An hour is over."})).unwrap();
        assert_eq!(line.read(&mut [0; 16]).unwrap(), 0);
    });
    let began = std::time::Instant::now();
    let said = place.start().run("echo begun; sleep 30");
    assert!(began.elapsed().as_secs() < 20);
    assert!(
        said.contains("stopped at a limit") && said.contains("begun"),
        "{said}"
    );
    assert!(said.contains("An hour is over."), "{said}");
    side.join().unwrap();
}

/// A request that may leave commands running, by its number.
fn keeping(number: usize, more: Value) -> Value {
    let mut start = start(false);
    start["request"] = json!(format!("r{number}"));
    start["checks"] = json!(true);
    start["background_s"] = json!(60);
    start["abilities"]["wakes"] = json!(true);
    let tools = start["tools"].as_array_mut().unwrap();
    for name in ["command_output", "stop_command"] {
        tools.push(json!({"name":name,"runs":"here"}));
    }
    for (name, value) in more.as_object().unwrap() {
        start[name] = value.clone();
    }
    start
}

/// Has the model do one thing in a request and end it. Returns the result of the call and the `finish`.
fn does(engine: &mut Engine, request: &str, name: &str, args: &Value) -> (String, Value) {
    let say = |engine: &mut Engine, message: Value| {
        let call = engine.next("model_call");
        assert_eq!(call["request"], request);
        engine.say(
            json!({"type":"model_result","request":request,"id":call["id"],
            "response":{"choices":[{"message":message}]}}),
        );
        call
    };
    let calls = json!([{"id":"c1","type":"function",
        "function":{"name":name,"arguments":args.to_string()}}]);
    say(
        engine,
        json!({"role":"assistant","content":"","tool_calls":calls}),
    );
    if name == "run_command" {
        let asked = engine.next("check");
        engine.say(json!({"type":"checked","request":request,"id":asked["id"],"ok":true}));
    }
    let call = say(
        engine,
        json!({"role":"assistant","content":"The command is running."}),
    );
    let messages = call["body"]["messages"].as_array().unwrap();
    let mut results = messages.iter().filter(|message| message["role"] == "tool");
    let said = results.next_back().unwrap()["content"]
        .as_str()
        .unwrap()
        .to_owned();
    (said, engine.next_but("finish", "model_call"))
}

#[test]
fn a_command_goes_on_after_its_request_and_begins_the_next_one() {
    if !sandboxes() {
        return;
    }
    let place = Place::new();
    let mut process = place.command().spawn().unwrap();
    let lines = BufReader::new(process.stdout.take().unwrap());
    let mut engine = Engine::of(process, lines);
    engine.say(json!({"type":"hello","versions":[2]}));
    engine.say(keeping(1, json!({})));
    let waits = "echo begun; until [ -e go ]; do sleep 0.05; done; echo over; exit 3";
    let args = json!({"command":waits,"background":true});
    let (first, finish) = does(&mut engine, "r1", "run_command", &args);
    let said = &first;
    assert!(said.contains("Started in the background as b1"), "{said}");
    assert!(said.contains("You are told when it ends"), "{said}");
    assert_eq!(finish["tasks"][0]["id"], "b1", "{finish}");
    assert_eq!(finish["outcome"], "completed");
    // It is told what the command printed last, during the request or after it.
    let shown = loop {
        let told = engine.tasks.take();
        let told = told.unwrap_or_else(|| engine.next("tasks"));
        if told["tasks"][0]["line"] == "begun" {
            break told;
        }
    };
    assert_eq!(shown["news"], json!([]));
    assert_eq!(shown["tasks"][0]["command"], waits);

    // The next request finds it, with a second one beside it.
    engine.say(keeping(2, json!({})));
    let args = json!({"id":"b1"});
    let (said, _) = does(&mut engine, "r2", "command_output", &args);
    assert!(said.contains("is running"), "{said}");
    // Its first words are told at the start if they come at once, else here, and only once.
    let told = [&first, &said].map(|said| said.matches("begun").count());
    assert_eq!(told.iter().sum::<usize>(), 1, "{first}\n{said}");
    engine.say(keeping(3, json!({})));
    let args = json!({"command":"sleep 30","background":true});
    let (said, finish) = does(&mut engine, "r3", "run_command", &args);
    assert!(said.contains("as b2"), "{said}");
    assert_eq!(finish["tasks"].as_array().unwrap().len(), 2);
    engine.say(json!({"type":"stop_task","id":"b2"}));

    std::fs::write(place.at("project/go"), "").unwrap();
    let news = loop {
        let told = engine.next("tasks");
        if told["news"] != json!([]) {
            assert_eq!(told["tasks"], json!([]));
            break told["news"].clone();
        }
    };
    // Who stopped the second one knows of it.
    assert_eq!(news.as_array().unwrap().len(), 1, "{news}");
    let text = news[0].as_str().unwrap();
    assert!(text.contains("Background command b1 ended with exit 3") && text.contains("over"));

    engine.say(keeping(4, json!({"parts":[],"news":news})));
    let call = engine.next("model_call");
    let messages = call["body"]["messages"].to_string();
    assert!(
        messages.contains("Automatic notice, not from the user"),
        "{messages}"
    );
    assert!(messages.contains("ended with exit 3"));
    engine.say(json!({"type":"model_result","request":"r4","id":call["id"],
        "response":{"choices":[{"message":{"role":"assistant","content":"It failed."}}]}}));
    let finish = engine.next("finish");
    assert_eq!(finish["reply"], "It failed.");
    assert!(finish["tasks"].is_null());
    // News that came too late for one request wait for the next one.
    engine.say(json!({"type":"untold","news":["Background command b9 ended."]}));
    assert_eq!(
        engine.next("tasks")["news"],
        json!(["Background command b9 ended."])
    );
}

/// Run a command that this side allows with `answer`, and return what the model is told.
fn checked(engine: &mut Engine, command: &str, answer: Value) -> String {
    engine.wants(json!({"command":command}));
    let asked = engine.next("check");
    assert_eq!(asked["name"], "run_command");
    assert_eq!(asked["args"]["command"], command);
    let mut answer = answer;
    answer["type"] = json!("checked");
    answer["request"] = json!("r1");
    answer["id"] = asked["id"].clone();
    engine.say(answer);
    let call = engine.next("model_call");
    let messages = call["body"]["messages"].as_array().unwrap();
    let said = messages.last().unwrap()["content"].as_str().unwrap();
    let said = said.to_owned();
    engine.say(
        json!({"type":"model_error","request":"r1","id":call["id"],"text":"again","passing":true}),
    );
    said
}

#[test]
fn the_other_side_decides_what_a_command_may_change() {
    if !sandboxes() {
        return;
    }
    let mut place = Place::new();
    place.commands["one_folder"] = json!({"HOME":"/tmp"});
    std::fs::create_dir_all(place.at("project/shop/inner")).unwrap();
    std::os::unix::fs::symlink("..", place.at("project/up")).unwrap();
    std::os::unix::fs::symlink(place.at("tmp"), place.at("project/out")).unwrap();
    let mut engine = place.start_checked();
    let write = "echo x > all; echo x > shop/one; echo x > /tmp/$RANDOM.txt; echo \"home $HOME\"";
    let files = || {
        ["project/all", "project/shop/one"].map(|name| {
            let path = place.at(name);
            let there = path.exists();
            let _ = std::fs::remove_file(path);
            there
        })
    };
    let kept = || {
        // The engine keeps files of its own there, too.
        let all = std::fs::read_dir(place.at("tmp")).unwrap().flatten();
        all.filter(|file| file.path().extension().is_some_and(|kind| kind == "txt"))
            .count()
    };

    let said = checked(
        &mut engine,
        write,
        json!({"ok":true,"read_only":true,"text":"Read-only."}),
    );
    assert!(said.contains("Read-only file system"), "{said}");
    let (_, after) = said.split_once("</data>").unwrap();
    assert!(after.contains("Read-only."), "{said}");
    assert_eq!((files(), kept()), ([false, false], 0));

    // The engine does not repeat a command, so each has a number.
    let command = format!("{write}; : 2");
    let said = checked(&mut engine, &command, json!({"ok":true,"folder":"shop"}));
    assert!(said.contains("home /tmp"), "{said}");
    assert_eq!((files(), kept()), ([false, true], 1));

    drop(engine);

    // Neither a link nor a way up leads out of the project or to all of it.
    for folder in ["up", "out", "shop/../..", "/", "", ".", "missing"] {
        let mut engine = place.start_checked();
        let command = format!("{write}; : {folder:?}");
        let said = checked(&mut engine, &command, json!({"ok":true,"folder":folder}));
        drop(engine);
        assert!(said.contains("did not start"), "{folder}: {said}");
        assert_eq!((files(), kept()), ([false, false], 1), "{folder}");
    }

    let mut engine = place.start_checked();
    let said = checked(
        &mut engine,
        "echo x > all; true",
        json!({"ok":false,"text":"The user asked for no commands."}),
    );
    assert!(said.contains("asked for no commands"), "{said}");
    assert_eq!(files(), [false, false]);
    checked(&mut engine, "echo y > all", json!({"ok":true}));
    assert_eq!(files(), [true, false]);
}

#[test]
fn a_stop_while_the_other_side_decides_runs_nothing() {
    if !sandboxes() {
        return;
    }
    let place = Place::new();
    let mut engine = place.start_checked();
    engine.wants(json!({"command":"touch began"}));
    let asked = engine.next("check");
    engine.say(json!({"type":"stop","request":"r1"}));
    assert_eq!(engine.next("finish")["outcome"], "stopped");
    engine.say(json!({"type":"checked","request":"r1","id":asked["id"],"ok":true}));
    std::thread::sleep(Duration::from_millis(300));
    assert!(!place.at("project/began").exists());
}

/// Asks the server at a socket for a page, as the browser's proxy does.
fn page(socket: &Path) -> String {
    let Ok(mut line) = UnixStream::connect(socket) else {
        return "no socket".into();
    };
    let wait = Some(std::time::Duration::from_secs(10));
    line.set_read_timeout(wait).unwrap();
    let mut said = String::new();
    let _ = line.write_all(b"GET /tide HTTP/1.0\r\n\r\n");
    let _ = line.read_to_string(&mut said);
    said
}
fn sockets(apps: &Path) -> Vec<String> {
    let names = std::fs::read_dir(apps).unwrap().map(|entry| {
        let name = entry.unwrap().file_name();
        name.into_string().unwrap()
    });
    let mut names: Vec<_> = names.collect();
    names.sort();
    names
}

/// The other side's end of the network for commands that never use it.
fn ways_out(place: &mut Place) {
    let folder = place.at("network");
    std::fs::create_dir(&folder).unwrap();
    let control = UnixListener::bind(folder.join("control")).unwrap();
    place.commands["network"] = json!(folder.join("control"));
    std::thread::spawn(move || {
        for (number, line) in control.incoming().flatten().enumerate() {
            let (door, key) = (format!("{number}.sock"), format!("{number}.key"));
            let way = UnixListener::bind(folder.join(&door)).unwrap();
            std::fs::write(folder.join(&key), "jarvis:key\n").unwrap();
            let mut line = line;
            writeln!(line, "{}", json!({"socket":door,"key":key})).unwrap();
            std::thread::spawn(move || {
                let _ = line.read(&mut [0; 16]);
                let _ = writeln!(line, "{}", json!({"note":""}));
                drop(way);
            });
        }
    });
}

fn apps_are_opened() -> Value {
    json!({"abilities":{"channel":"web","outside":"web","wakes":true,"live_apps":true}})
}

/// Says that this chat's tools open what a command serves.
fn serving(place: &mut Place) -> std::path::PathBuf {
    let apps = place.at("apps");
    std::fs::create_dir(&apps).unwrap();
    place.commands["apps"] = json!(apps);
    apps
}

#[test]
fn what_a_command_serves_is_reached_at_its_own_socket_until_it_ends() {
    if !sandboxes() {
        return;
    }
    let mut place = Place::new();
    let apps = serving(&mut place);
    ways_out(&mut place);
    // A service of this computer on the port that the command names.
    let here = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = here.local_addr().unwrap().port();
    let mut engine = place.waiting();
    let serves = apps_are_opened();
    engine.say(keeping(1, serves.clone()));
    // It can neither find the folder of the sockets nor what it was started with.
    let command = format!(
        "ls -l {} /proc/self/fd 2>&1; mkdir -p www; echo high > www/tide; cd www; exec python3 -u -m http.server --bind 127.0.0.1 {port}",
        apps.display()
    );
    let args = json!({"command":command,"background":true,"port":port});
    let (first, _) = does(&mut engine, "r1", "run_command", &args);
    assert!(first.contains("in the background as b1"), "{first}");
    let socket = apps.join(format!("b1.{port}.sock"));
    assert_eq!(sockets(&apps), [format!("b1.{port}.sock")]);
    let until = std::time::Instant::now() + std::time::Duration::from_secs(10);
    let mut said = page(&socket);
    while !said.contains("high") && std::time::Instant::now() < until {
        std::thread::sleep(std::time::Duration::from_millis(100));
        said = page(&socket);
    }
    assert!(said.ends_with("high\n"), "{said}");
    here.set_nonblocking(true).unwrap();
    assert!(
        here.accept().is_err(),
        "a service of this computer was reached"
    );

    engine.say(keeping(2, serves.clone()));
    let id = json!({"id":"b1"});
    let (told, _) = does(&mut engine, "r2", "command_output", &id);
    let seen = format!("{first}{told}");
    assert!(seen.contains("No such file or directory"), "{seen}");
    assert!(!seen.contains("socket:"), "{seen}");

    // The next request still has it, and two are the most.
    engine.say(keeping(3, serves.clone()));
    let other = json!({"command":"sleep 60","port":4000});
    let (said, _) = does(&mut engine, "r3", "run_command", &other);
    assert!(said.contains("in the background as b2"), "{said}");
    assert_eq!(
        page(&apps.join("b2.4000.sock")),
        "",
        "nothing listens there"
    );
    engine.say(keeping(4, serves.clone()));
    let (said, _) = does(&mut engine, "r4", "run_command", &other);
    assert!(said.contains("serve an app already: b1, b2"), "{said}");
    engine.say(keeping(5, serves));
    let (said, _) = does(&mut engine, "r5", "stop_command", &id);
    assert!(said.contains("stopped"), "{said}");
    let until = std::time::Instant::now() + std::time::Duration::from_secs(10);
    while socket.exists() && std::time::Instant::now() < until {
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
    assert_eq!(sockets(&apps), ["b2.4000.sock"]);
}

#[test]
fn no_port_is_opened_where_the_other_side_named_no_folder_for_it() {
    if !sandboxes() {
        return;
    }
    let mut place = Place::new();
    let mut engine = place.waiting();
    engine.say(keeping(1, apps_are_opened()));
    let args = json!({"command":"sleep 60","port":4000});
    let (said, _) = does(&mut engine, "r1", "run_command", &args);
    assert!(
        said.contains("No port of a command can be opened here"),
        "{said}"
    );
    drop(engine);
    // A command that could see the folder could take another's place in it.
    let apps = serving(&mut place);
    assert!(place.refused().contains("needs a network"));
    place.commands["network"] = json!(place.at("network"));
    let mounts = place.commands["mounts"].as_array_mut().unwrap();
    mounts.push(json!({"from":apps,"to":"/opt/apps"}));
    let said = place.refused();
    assert!(said.contains("Commands must not get"), "{said}");
}
