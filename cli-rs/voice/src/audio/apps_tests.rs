use super::{super::platform::tests::left_by_a_killed_program, *};
use serde_json::json;
use std::{fs::OpenOptions, io::Write, path::Path};

const PAUSE: Duration = Duration::from_millis(10);

fn node(id: u64, name: &str, client: u64, more: Value) -> Value {
    let mut props = json!({"media.class":"Stream/Output/Audio","node.name":name,
        "object.serial":id + 1000,"client.id":client});
    let more = more.as_object().unwrap().clone();
    props.as_object_mut().unwrap().extend(more);
    json!({"id":id,"info":{"state":"running","props":props}})
}
fn client(id: u64, name: &str, pid: u32) -> Value {
    json!({"id":id,"info":{"props":{"application.name":name,"pipewire.sec.pid":pid}}})
}
fn link(id: u64, from: u64, to: u64) -> Value {
    json!({"id":id,"info":{"output-node-id":from,"input-node-id":to}})
}
fn gone(id: u64) -> Value {
    json!({"id":id,"info":null})
}
fn graph(objects: Value) -> Graph {
    let mut graph = Graph::default();
    graph.apply(&objects);
    graph
}
fn apps(names: &[&str]) -> Vec<String> {
    names.iter().map(|name| (*name).to_owned()).collect()
}
fn serials(names: &[&str]) -> HashSet<String> {
    apps(names).into_iter().collect()
}

#[test]
fn only_what_a_named_app_plays_now_is_found() {
    let graph = graph(json!([
        node(1, "WEBRTC VoiceEngine", 50, json!({"application.process.binary":"Discord"})),
        node(2, "output", 51, json!({})),
        client(51, "discord", 70),
        node(3, "Firefox", 52, json!({"media.name":"discord"})),
        node(4, "discord microphone", 50, json!({"media.class":"Audio/Source"})),
        node(5, "discord recorder", 50, json!({"media.class":"Stream/Input/Audio"})),
        {"id":6,"info":{"state":"idle","props":{"media.class":"Stream/Output/Audio",
            "node.name":"discord","object.serial":1006}}},
        {"id":7,"info":{"state":"running","props":{"media.class":"Stream/Output/Audio",
            "node.name":"discord"}}},
    ]));
    let found = |names: &[&str]| graph.playing(&apps(names), |_| false);
    assert_eq!(found(&["discord"]), serials(&["1001", "1002"]));
    assert_eq!(found(&[" DISCORD "]), serials(&["1001", "1002"]));
    assert_eq!(found(&["firefox", "webrtc"]), serials(&["1001", "1003"]));
    // No name is nobody, never everything.
    for none in [&[][..], &[""], &["  "], &["steam"]] {
        assert_eq!(found(none), serials(&[]), "{none:?}");
    }
}

#[test]
fn jarvis_never_hears_itself() {
    let graph = graph(json!([
        // A name that a wide setting would match, from this process and from what it started.
        node(1, "pw-cat", 50, json!({"application.process.id":"7"})),
        node(2, "pw-cat", 51, json!({})),
        client(51, "pw-cat", 7),
        node(3, "pw-cat", 52, json!({})),
        client(52, "pw-cat", 8),
        // Jarvis in another terminal.
        node(4, NAME, 52, json!({"application.name":"pw-cat"})),
    ]));
    let found = graph.playing(&apps(&["pw-cat", "jarvis"]), |pid| pid == 7);
    assert_eq!(found, serials(&["1003"]));
}

#[test]
fn a_process_and_what_it_started_are_ours() {
    let mut child = Command::new("/bin/sh")
        .args(["-c", "sleep 20 & echo $!; wait"])
        .stdout(Stdio::piped())
        .spawn()
        .map(Helper)
        .unwrap();
    let mut line = String::new();
    let mut output = BufReader::new(child.0.stdout.take().unwrap());
    std::io::BufRead::read_line(&mut output, &mut line).unwrap();
    let grandchild: u32 = line.trim().parse().unwrap();
    assert!(ours(std::process::id()));
    assert!(ours(child.0.id()));
    assert!(ours(grandchild));
    assert!(!ours(1));
    assert!(!ours(u32::MAX));
    let _ = Command::new("/bin/kill").arg(line.trim()).status();
}

#[test]
fn whatever_feeds_a_recorder_is_seen() {
    let mut graph = graph(json!([
        node(1, "discord", 50, json!({})),
        node(2, "microphone", 40, json!({"media.class":"Audio/Source"})),
        node(
            3,
            "recorder",
            60,
            json!({"media.class":"Stream/Input/Audio"})
        ),
        client(60, "recorder", 900),
        node(
            4,
            "another recorder",
            61,
            json!({"media.class":"Stream/Input/Audio"})
        ),
        client(61, "another", 901),
        link(10, 2, 4),
    ]));
    assert_eq!(graph.feeds(900), serials(&[]));
    graph.apply(&json!([link(11, 1, 3)]));
    assert_eq!(graph.feeds(900), serials(&["1001"]));
    graph.apply(&json!([link(12, 2, 3)]));
    assert_eq!(graph.feeds(900), serials(&["1001", "1002"]));
    // A source that the graph does not name counts as another one.
    graph.apply(&json!([gone(12), link(13, 99, 3)]));
    assert_eq!(graph.feeds(900), serials(&["1001", ""]));
}

#[test]
fn a_part_of_an_object_changes_only_that_part() {
    let mut graph = graph(json!([node(1, "discord", 50, json!({}))]));
    let found = |graph: &Graph| graph.playing(&apps(&["discord"]), |_| false).len();
    graph.apply(&json!([{"id":1,"info":{"state":"idle"}}]));
    assert_eq!(found(&graph), 0);
    graph.apply(&json!([{"id":1,"info":{"state":"running"}}, {"id":2}, {"other":true}]));
    assert_eq!(found(&graph), 1);
    graph.apply(&json!([gone(1)]));
    assert_eq!(found(&graph), 0);
}

fn tone(value: i16) -> Frame {
    let mut frame = [0; 2 * SAMPLES];
    for bytes in frame.as_chunks_mut::<2>().0 {
        *bytes = value.to_le_bytes();
    }
    frame
}

#[test]
fn streams_are_added_however_their_frames_arrive() {
    let mut mix = Mix::default();
    let now = Instant::now();
    let both = [1, 2];
    assert_eq!(mix.add(1, tone(5), now, &both), [tone(5)]);
    // The other one is waited for from its first frame on.
    assert!(mix.add(2, tone(30000), now, &both).is_empty());
    assert_eq!(mix.add(1, tone(30000), now, &both), [tone(i16::MAX)]);
    // Two frames of each at once, as real recorders send them.
    assert!(mix.add(1, tone(10), now, &both).is_empty());
    assert!(mix.add(1, tone(20), now, &both).is_empty());
    assert_eq!(mix.add(2, tone(1), now, &both), [tone(11)]);
    assert_eq!(mix.add(2, tone(2), now, &both), [tone(22)]);
}

#[test]
fn a_silent_stream_holds_the_others_up_only_for_a_moment() {
    let start = Instant::now();
    let both = [1, 2];
    let waiting = || {
        let mut mix = Mix::default();
        mix.add(2, tone(1), start, &both);
        assert!(mix.add(1, tone(7), start, &both).is_empty());
        mix
    };
    // By the clock.
    let late = start + ACTIVE;
    assert_eq!(waiting().add(1, tone(8), late, &both), [tone(7), tone(8)]);
    // Gone from the graph.
    assert_eq!(waiting().add(1, tone(8), start, &[1]), [tone(7), tone(8)]);
    // By what is waiting: a burst cannot grow without end.
    let mut mix = waiting();
    let sent: usize = (0..100)
        .map(|_| mix.add(1, tone(7), start, &both).len())
        .sum();
    assert_eq!(101 - sent as u128, ACTIVE.as_millis() / FRAME.as_millis());
}

/// Stand-ins: the graph is a file that the test writes to, and a recorder plays the tone 7 at
/// about the right speed and leaves its process ID.
struct Pretend {
    dir: tempfile::TempDir,
    frames: Receiver<Frame>,
    _input: Input,
}
impl Pretend {
    fn new() -> Self {
        Self::with("while cat tone; do sleep 0.03; done")
    }
    /// The recorder does this once it left its process ID.
    fn with(play: &'static str) -> Self {
        let dir = tempfile::tempdir().unwrap();
        fs::write(dir.path().join("graph"), "").unwrap();
        fs::write(dir.path().join("tone"), tone(7)).unwrap();
        let shell = |dir: &Path, script: &str| {
            let mut command = tool("sh").unwrap();
            command.args(["-c", script]).current_dir(dir);
            quiet(command)
        };
        let (at, to) = (dir.path().to_owned(), dir.path().to_owned());
        let programs = Programs {
            pause: PAUSE,
            watch: Box::new(move || {
                Some(shell(&at, "echo $$ > watcher; exec tail -c +1 -f graph"))
            }),
            record: Box::new(move |serial| {
                Some(shell(&to, &format!("echo $$ >> pid.{serial}; {play}")))
            }),
        };
        let (tx, frames) = mpsc::sync_channel(1024);
        let input = start(&apps(&["discord"]), programs, Box::new(|_| false), tx).unwrap();
        Self {
            dir,
            frames,
            _input: input,
        }
    }
    fn say(&self, objects: Value) {
        let path = self.dir.path().join("graph");
        let mut graph = OpenOptions::new().append(true).open(path).unwrap();
        writeln!(graph, "{objects}").unwrap();
    }
    /// The process IDs of the recorders started for a stream, once there are `count`.
    fn recorders(&self, serial: &str, count: usize) -> Vec<u32> {
        let path = self.dir.path().join(format!("pid.{serial}"));
        let started = Instant::now();
        loop {
            let text = fs::read_to_string(&path).unwrap_or_default();
            let pids: Vec<_> = text.lines().filter_map(|pid| pid.parse().ok()).collect();
            if pids.len() >= count && text.ends_with('\n') {
                return pids;
            }
            assert!(started.elapsed() < Duration::from_secs(10), "no recorder");
            thread::sleep(PAUSE);
        }
    }
    fn next(&self) -> Option<Frame> {
        self.frames.recv_timeout(Duration::from_secs(5)).ok()
    }
    fn quiet(&self) -> bool {
        thread::sleep(Duration::from_millis(150));
        self.frames.try_recv().is_err()
    }
}

#[test]
fn nothing_records_an_app_after_the_program_was_killed() {
    let test = "audio::apps::tests::nothing_records_an_app_after_the_program_was_killed";
    let left = left_by_a_killed_program(test, 2, |dir| {
        // An app that says nothing: its recorder writes nothing and notices no closed pipe.
        let pretend = Pretend::with("exec sleep 60");
        pretend.say(json!([node(1, "discord", 50, json!({}))]));
        let recorder = pretend.recorders("1001", 1)[0];
        let watcher = fs::read_to_string(pretend.dir.path().join("watcher")).unwrap();
        fs::write(dir.join("pid.recorder"), recorder.to_string()).unwrap();
        fs::write(dir.join("pid.watcher"), watcher).unwrap();
        pretend
    });
    assert!(left.is_empty(), "{left:?}");
}

/// The recorder `pid` as the graph shows it, fed by the node `from`.
fn fed(pid: u32, from: u64) -> Value {
    json!([
        client(60, "pw-cat", pid),
        node(
            61,
            "pw-cat",
            60,
            json!({"media.class":"Stream/Input/Audio"})
        ),
        link(62, from, 61)
    ])
}
fn runs(pid: u32) -> bool {
    Path::new(&format!("/proc/{pid}")).exists()
}

#[test]
fn a_recorder_counts_only_while_the_stream_alone_feeds_it() {
    let pretend = Pretend::new();
    let microphone = node(2, "microphone", 40, json!({"media.class":"Audio/Source"}));
    pretend.say(json!([node(1, "discord", 50, json!({})), microphone]));
    let pid = pretend.recorders("1001", 1)[0];
    assert!(pretend.quiet(), "heard before the graph showed its source");
    // Another change says no more about it.
    pretend.say(json!([node(3, "music", 51, json!({}))]));
    assert!(pretend.quiet(), "heard although the graph showed no source");
    pretend.say(fed(pid, 1));
    assert_eq!(pretend.next(), Some(tone(7)));
    // The session manager moves it to the microphone.
    pretend.say(fed(pid, 2));
    let started = Instant::now();
    while runs(pid) {
        assert!(started.elapsed() < Duration::from_secs(5), "still records");
        thread::sleep(PAUSE);
    }
    // What came before the change, and then silence only.
    while pretend.next().unwrap() == tone(7) {}
    assert!((0..20).all(|_| pretend.next() == Some(tone(0))));
}

#[test]
fn the_sound_ends_in_silence_and_goes_on_with_the_next_stream() {
    let pretend = Pretend::new();
    pretend.say(json!([node(1, "discord", 50, json!({}))]));
    pretend.say(fed(pretend.recorders("1001", 1)[0], 1));
    assert_eq!(pretend.next(), Some(tone(7)));
    pretend.say(json!([gone(1), gone(60), gone(61), gone(62)]));
    let ended = Instant::now();
    let mut silence = 0;
    while let Ok(frame) = pretend.frames.recv_timeout(TAIL / 2) {
        silence += usize::from(frame == tone(0));
        assert!(ended.elapsed() < TAIL * 3, "never ends");
    }
    // At the speed of real sound, so that a sentence ends when it should.
    let expected = (TAIL.as_millis() / FRAME.as_millis()) as usize;
    assert!(
        (expected * 8 / 10..=expected).contains(&silence),
        "{silence}"
    );
    pretend.say(json!([node(3, "discord", 50, json!({}))]));
    pretend.say(fed(pretend.recorders("1003", 1)[0], 3));
    assert_eq!(pretend.next(), Some(tone(7)));
}

#[test]
fn a_recorder_that_ended_is_tried_again_after_a_while() {
    let pretend = Pretend::new();
    pretend.say(json!([node(1, "discord", 50, json!({}))]));
    let pid = pretend.recorders("1001", 1)[0];
    let started = Instant::now();
    let status = Command::new("/bin/kill").arg(pid.to_string()).status();
    assert!(status.unwrap().success());
    pretend.recorders("1001", 2);
    assert!(started.elapsed() >= AGAIN);
}

#[test]
fn without_pipewire_it_gives_up_and_says_so() {
    for script in [None, Some("exit 1"), Some("echo not JSON")] {
        let programs = Programs {
            pause: PAUSE,
            watch: Box::new(move || {
                let mut command = Command::new("/bin/sh");
                command.args(["-c", script?]);
                Some(quiet(command))
            }),
            record: Box::new(|_| panic!("nothing to record")),
        };
        let (tx, frames) = mpsc::sync_channel(4);
        let input = start(&apps(&["discord"]), programs, Box::new(|_| false), tx).unwrap();
        let end = frames.recv_timeout(Duration::from_secs(10));
        assert_eq!(end, Err(RecvTimeoutError::Disconnected), "{script:?}");
        drop(input);
    }
}

/// The real programs against a real PipeWire: `voice/tests/private-pipewire.sh` starts one with no
/// device in it.
#[test]
#[ignore = "needs a private PipeWire"]
fn in_a_private_pipewire_only_the_named_app_is_heard() {
    let dir = tempfile::tempdir().unwrap();
    let play = |name: &str, value: i16| {
        let path = dir.path().join(name);
        fs::write(&path, tone(value).repeat(1000)).unwrap();
        let mut command = Command::new("/usr/bin/pw-cat");
        command
            .args(["--playback", "--raw", "--rate=16000", "--channels=1"])
            .args(["--format=s16", "--latency=32ms", "-P"])
            .args([&format!("{{ node.name = {name} }}"), "-"])
            .stdin(fs::File::open(path).unwrap());
        Helper(command.spawn().unwrap())
    };
    // Both listen for Jarvis by its name, too. Every player here is a child of this process, so the
    // second one, which knows its own processes, must hear nothing at all.
    let named = apps(&["call", "jarvis"]);
    let tap = |ours: Box<dyn Fn(u32) -> bool + Send>| {
        let (tx, frames) = mpsc::sync_channel(4096);
        let programs = Programs::of_pipewire().unwrap();
        (start(&named, programs, ours, tx).unwrap(), frames)
    };
    let (_input, frames) = tap(Box::new(|_| false));
    let (_own_input, own_frames) = tap(Box::new(ours));
    let heard = || {
        let frame = frames.recv_timeout(Duration::from_secs(3)).ok()?;
        Some(i16::from_le_bytes([frame[600], frame[601]]))
    };
    let _music = play("music", 9000);
    let _own = play(NAME, 5000);
    assert_eq!(heard(), None, "only music and Jarvis play");
    let call = play("a-call", 700);
    let levels: Vec<_> = std::iter::from_fn(heard).take(60).collect();
    // On a busy computer a player may miss its moment, so a stretch without it is no fault. Any
    // other level would be the sound of something else.
    let only = |levels: &[i16], theirs: &[i16]| {
        let near = |level: i16, to: i16| (level - to).abs() < 40;
        let known = |level: &i16| *level == 0 || theirs.iter().any(|to| near(*level, *to));
        assert!(levels.iter().all(known), "{levels:?}");
        let whole = levels.iter().filter(|level| near(**level, theirs[0]));
        whole.count() * 2 > levels.len()
    };
    assert!(only(&levels[20..], &[700]), "{levels:?}");
    let second = play("another-call", 1100);
    let levels: Vec<_> = std::iter::from_fn(heard).take(120).collect();
    assert!(only(&levels[90..], &[1800, 1100, 700]), "{levels:?}");
    drop((call, second));
    let rest: Vec<_> = std::iter::from_fn(heard).collect();
    let last = rest.iter().rposition(|level| *level != 0).unwrap_or(0);
    assert!(last < 40, "{rest:?}");
    assert_eq!(
        own_frames.try_recv(),
        Err(mpsc::TryRecvError::Empty),
        "its own players"
    );
}
