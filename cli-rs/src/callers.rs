//! `jarvis --pc-audio`: the people in a call talk to Jarvis, and nobody else (ADR 0078). What they
//! may have done is decided in `jarvis_gateway::callers`; here is how they are heard and answered.
use crate::{
    Profile, Reply,
    host::{self, Runtime},
    interactive, storage,
};
use anyhow::{Result, anyhow, ensure};
use jarvis_engine::{
    Interaction,
    agent::{self, Asked, overheard},
};
use jarvis_gateway::{Gateway, callers};
use serde_json::{Value, json};
use sound::FollowUp;
use std::{
    path::Path,
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering},
        mpsc::{self, Receiver, Sender},
    },
    thread,
    time::{Duration, Instant},
};

const DISCLOSURE: &str = "The people in the call can now talk to Jarvis. What they say goes to your signed-in server to find the wake word and to write requests down, so let them know. They hear Jarvis when you share your whole screen with sound.";
/// How long after an answer a request needs no wake word.
const FOLLOW_UP: Duration = Duration::from_secs(10);
/// Requests are answered one after another. More than this many do not wait.
const WAITING: usize = 3;
/// How long after a failure the listener begins again.
const AGAIN: Duration = Duration::from_secs(5);
/// Whose words these are, as the model reads it.
const CALLED: &str = "Someone in the call says to you:";
const FOLLOWED: &str =
    "Heard in the call right after your answer, without your name, so perhaps not meant for you:";

/// Why the mode cannot begin, if it cannot.
pub fn closed(p: &Profile) -> Option<String> {
    if !cfg!(all(feature = "voice", target_os = "linux")) {
        return Some("jarvis: --pc-audio needs Linux with PipeWire.".into());
    }
    p.callers_apps().is_empty().then(|| {
        let file = p.config.join("config.toml");
        format!(
            "jarvis: --pc-audio is off. Set `enabled = true` and the apps to hear, such as `apps = [\"discord\"]`, under `[pc_audio]` in {}.",
            file.display()
        )
    })
}

#[derive(Default)]
struct Call {
    /// The mode ends.
    over: AtomicBool,
    /// What Jarvis does now is stopped.
    stop: AtomicBool,
    speaking: AtomicBool,
    waiting: AtomicUsize,
    follow_up: FollowUp,
}
impl Call {
    fn is_over(&self) -> bool {
        self.over.load(Ordering::Acquire)
    }
    fn end(&self) {
        self.over.store(true, Ordering::Release);
        self.stop.store(true, Ordering::Release);
    }
}

#[derive(Debug, PartialEq)]
struct Request {
    words: String,
    follow_up: bool,
}

/// What the listener heard. It never waits for Jarvis, so that the wake word can stop an answer.
fn heard(call: &Call, event: &Value, requests: &Sender<Request>, screen: &Sender<Value>) {
    let text = |key: &str| storage::redacted(event[key].as_str().unwrap_or_default());
    match event["type"].as_str() {
        Some("wake") => {
            if call.speaking.load(Ordering::Acquire) {
                call.stop.store(true, Ordering::Release);
            }
            show(
                screen,
                json!({"type":"notice","quiet":true,"text":"Listening"}),
            );
        }
        Some("final") => {
            if call.waiting.fetch_add(1, Ordering::AcqRel) >= WAITING {
                call.waiting.fetch_sub(1, Ordering::AcqRel);
                show(
                    screen,
                    notice("Too many requests at once. One was left out."),
                );
                return;
            }
            let _ = requests.send(Request {
                words: event["text"].as_str().unwrap_or_default().to_owned(),
                follow_up: event["follow_up"] == true,
            });
        }
        // Why listening ended is told by who begins it again.
        Some("error") if event["fatal"] != true => show(screen, notice(&text("error"))),
        _ => {}
    }
}
fn notice(text: &str) -> Value {
    json!({"type":"notice","text":text})
}
fn show(screen: &Sender<Value>, event: Value) {
    let _ = screen.send(event);
}

/// Listen until the mode ends. What stops it, such as a lost connection, is tried again.
fn listen(
    call: &Call,
    mut once: impl FnMut(&mut dyn FnMut(Value)) -> Result<(), String>,
    requests: &Sender<Request>,
    screen: &Sender<Value>,
) {
    let mut told = String::new();
    while !call.is_over() {
        let result = once(&mut |event| heard(call, &event, requests, screen));
        if call.is_over() {
            return;
        }
        let why = result.err().unwrap_or_else(|| "Listening ended.".into());
        let why = format!("{} Trying again.", storage::redacted(&why));
        if why != told {
            show(screen, notice(&why));
            told = why;
        }
        let began = Instant::now();
        while began.elapsed() < AGAIN && !call.is_over() {
            thread::sleep(Duration::from_millis(50));
        }
    }
}

fn plain(text: &str) -> Vec<String> {
    let words = text.split(|c: char| !c.is_alphanumeric());
    let words = words.filter(|word| !word.is_empty());
    words.map(str::to_lowercase).collect()
}
/// Whether these words are Jarvis's own answer, sent back by a caller's microphone. Short ones could
/// as well be the caller's choice from it.
fn echoes(words: &str, answer: &str) -> bool {
    let (words, answer) = (plain(words), plain(answer));
    if words.len() < 4 {
        return false;
    }
    // The longest run of common words in the same order.
    let mut best = vec![0; answer.len() + 1];
    for word in &words {
        let mut before = 0;
        for (at, known) in answer.iter().enumerate() {
            let here = best[at + 1];
            best[at + 1] = if word == known {
                before + 1
            } else {
                here.max(best[at])
            };
            before = here;
        }
    }
    best[answer.len()] * 5 >= words.len() * 4
}

/// The screen of the mode. Nobody is there to answer a question, so the rules do.
struct Screen<'a>(&'a Sender<Value>);
impl Interaction for Screen<'_> {
    fn emit(&mut self, event: Value) {
        show(self.0, event);
    }
    fn approve(&mut self, asked: Value) -> String {
        let name = asked["op"].as_str().unwrap_or_default();
        let theirs = asked["kind"] == "remote" && callers::may(name, &asked["args"]);
        if theirs { "once" } else { "deny" }.into()
    }
}

/// Answer one request. Nothing comes back when it was not meant for Jarvis, or was stopped.
fn answer(
    rt: &mut Runtime,
    asked: &Request,
    call: &Call,
    screen: &Sender<Value>,
) -> Result<String> {
    show(screen, json!({"type":"accepted","text":asked.words}));
    show(screen, json!({"type":"status","busy":true}));
    let began = Instant::now();
    let note = if asked.follow_up { FOLLOWED } else { CALLED };
    rt.host.hear(&asked.words);
    let request = Asked {
        input: &overheard(note, &asked.words),
        typed: "",
        references: &[],
        overheard: Some(std::slice::from_ref(&asked.words)),
        beside: "",
        submission: Default::default(),
        ran: None,
    };
    let reply = match rt.turn_with(request, &call.stop, &mut Screen(screen)) {
        Err(why) if why.is::<agent::Cancelled>() || call.stop.load(Ordering::Acquire) => {
            show(screen, json!({"type":"answer","text":"","cancelled":true}));
            return Ok(String::new());
        }
        reply => reply?,
    };
    if reply.trim().is_empty() {
        show(screen, json!({"type":"status","busy":false}));
        return Ok(reply);
    }
    show(
        screen,
        json!({"type":"answer","text":reply,"elapsed":began.elapsed().as_secs_f64()}),
    );
    Ok(reply)
}

/// Answer the requests one after another, until nobody listens any more.
fn serve(
    rt: &mut Runtime,
    call: &Call,
    requests: &Receiver<Request>,
    screen: &Sender<Value>,
    mut say: impl FnMut(&Gateway, &str, &AtomicBool) -> Result<(), String>,
) -> Result<()> {
    let mut last = String::new();
    for asked in requests {
        call.waiting.fetch_sub(1, Ordering::AcqRel);
        if asked.follow_up && echoes(&asked.words, &last) {
            call.follow_up.give_back();
            continue;
        }
        if call.is_over() {
            break;
        }
        ensure!(rt.active(), "Sign-in changed. Start again.");
        call.follow_up.end();
        call.stop.store(false, Ordering::Release);
        if call.is_over() {
            break; // It ended in between, and `stop` was taken back just now.
        }
        let reply = match answer(rt, &asked, call, screen) {
            Ok(reply) => reply,
            Err(why) => {
                show(
                    screen,
                    json!({"type":"error","text":storage::redacted(&why.to_string())}),
                );
                continue;
            }
        };
        if reply.trim().is_empty() {
            continue;
        }
        let speaking = |now: bool| {
            call.speaking.store(now, Ordering::Release);
            show(screen, json!({"type":"status","speaking":now}));
        };
        speaking(true);
        let said = say(&rt.host.gateway, &reply, &call.stop);
        speaking(false);
        match said {
            // Who stopped it with the wake word is asking something already.
            Ok(()) if !call.stop.load(Ordering::Acquire) => call.follow_up.allow(FOLLOW_UP),
            Ok(()) => {}
            Err(why) => show(screen, notice(&storage::redacted(&why))),
        }
        last = reply;
    }
    Ok(())
}

/// What the screen shows as it opens.
fn first_frame(rt: &Runtime, apps: &[String], effort: &str) -> Value {
    let p = &rt.host.p;
    json!({"version":crate::display_version(),"build":option_env!("JARVIS_BUILD_NUMBER").unwrap_or("dev"),
        "date":option_env!("JARVIS_BUILD_DATE").unwrap_or("development"),"session_id":rt.host.session.conv.sid,
        "notice":rt.host.session.notice,
        "model":rt.host.model,"effort":effort,"mode":"ask","callers":apps,"no_voice":true,"attachments":false,
        "time_format":p.text("chat","time_format","12h"),"number_format":p.text("chat","number_format","comma"),
        "monitor_resources":false})
}

pub fn run(p: Profile, effort: Option<&str>) -> Result<Reply> {
    enter(p, effort, &alone::session())
}
/// `folder`: where the voice service of the same user looks whether the mode runs.
fn enter(p: Profile, effort: Option<&str>, folder: &Path) -> Result<Reply> {
    let _runs = alone::announce(folder)?;
    let apps = p.callers_apps();
    let effort = effort.unwrap_or_else(|| p.effort()).to_owned();
    let vad = p.vad_path();
    let mut rt = host::open_for_callers(p, &effort)?;
    let call = Call::default();
    let ears = Gateway::new(rt.host.p.state.clone()).map_err(anyhow::Error::msg)?;
    ensure!(
        ears.account() == rt.host.gateway.account(),
        "Sign-in changed"
    );
    let model = ears.probe(None, &call.stop).unwrap_or_default();
    interactive::apply_model(&mut rt, &model);
    let initial = first_frame(&rt, &apps, &effort);
    let (events, input) = mpsc::channel::<Value>();
    let (screen, display) = mpsc::channel();
    let (tx, requests) = mpsc::channel();
    thread::scope(|scope| {
        let call = &call;
        let keys = scope.spawn(move || {
            // The display ends with an event or by dropping its side.
            for event in input {
                match event["type"].as_str() {
                    Some("exit") => break,
                    Some("cancel") => call.stop.store(true, Ordering::Release),
                    _ => {}
                }
            }
            call.end();
        });
        let theirs = screen.clone();
        scope.spawn(move || {
            show(&theirs, notice(DISCLOSURE));
            let once = |notify: &mut dyn FnMut(Value)| {
                sound::listen(&ears, &vad, &apps, &call.follow_up, &call.over, notify)
            };
            listen(call, once, &tx, &theirs);
        });
        let worker = scope.spawn(move || {
            let result = serve(&mut rt, call, &requests, &screen, sound::say);
            call.end();
            show(&screen, json!({"type":"exit"}));
            result
        });
        let shown = jarvis_terminal::run(initial, events, display);
        call.end();
        let _ = keys.join();
        worker
            .join()
            .map_err(|_| anyhow!("Client worker stopped"))??;
        shown?;
        Ok(Reply::message(0, ""))
    })
}

/// Says that the mode runs, and lets it run only once.
#[cfg(target_os = "linux")]
mod alone {
    use super::{Duration, Instant, Path, Result, callers, ensure, thread};
    use anyhow::{Context, bail};
    use std::{
        fs::{File, Metadata, TryLockError},
        os::unix::fs::{MetadataExt, OpenOptionsExt},
        path::PathBuf,
    };

    /// How long somebody else may hold the lock. The voice service looks for a moment only.
    pub const HELD: Duration = Duration::from_secs(1);
    const UNTOLD: &str = "--pc-audio could not tell the voice service that it runs";

    /// The mode runs for as long as this is held. The voice service of the same user must not take a
    /// caller's voice from the speakers for the user at the microphone, and a second client would
    /// answer every caller twice. The kernel lets go of the lock when this program ends, however
    /// that happens.
    pub fn announce(folder: &Path) -> Result<File> {
        let told = || folder.display();
        let found = folder.metadata().ok().filter(Metadata::is_dir);
        let Some(found) = found else {
            bail!(
                "--pc-audio needs the folder of your session, and {} is not there.",
                told()
            );
        };
        // Somebody else could hold the lock there, or put another file in its place.
        ensure!(
            found.uid() == rustix::process::geteuid().as_raw() && found.mode() & 0o022 == 0,
            "--pc-audio needs a folder of your session that nobody else may write to, and {} is none.",
            told()
        );
        let untold = || format!("{UNTOLD}: {} cannot be used", told());
        let flags = rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK;
        let file = File::options()
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .custom_flags(flags.bits() as i32)
            .open(folder.join(callers::running()))
            .with_context(untold)?;
        let began = Instant::now();
        loop {
            match file.try_lock() {
                Ok(()) => return Ok(file),
                Err(TryLockError::WouldBlock) if began.elapsed() < HELD => {
                    thread::sleep(Duration::from_millis(20));
                }
                Err(TryLockError::WouldBlock) => {
                    bail!("Another Jarvis listens to a call already. End that one first.")
                }
                Err(TryLockError::Error(why)) => return Err(why).with_context(untold),
            }
        }
    }
    /// The runtime folder as the voice service finds it (`jarvis.paths.runtime_dir`).
    pub fn session() -> PathBuf {
        std::env::var_os("XDG_RUNTIME_DIR")
            .map(PathBuf::from)
            .filter(|folder| folder.is_absolute())
            .unwrap_or_else(|| format!("/run/user/{}", rustix::process::getuid().as_raw()).into())
    }
}
/// Elsewhere the mode never begins: `closed` says why.
#[cfg(not(target_os = "linux"))]
mod alone {
    use super::{Path, Result};

    pub fn announce(_: &Path) -> Result<Option<std::fs::File>> {
        Ok(None)
    }
    pub fn session() -> std::path::PathBuf {
        Default::default()
    }
}

#[cfg(feature = "voice")]
mod sound {
    use super::{AtomicBool, Gateway, Value};
    pub use jarvis_voice::FollowUp;
    pub use jarvis_voice::speak_shared as say;

    pub fn listen(
        g: &Gateway,
        vad: &std::path::Path,
        apps: &[String],
        follow_up: &FollowUp,
        over: &AtomicBool,
        notify: &mut dyn FnMut(Value),
    ) -> Result<(), String> {
        let sound = jarvis_voice::Sound::Apps(apps);
        jarvis_voice::listen(g, vad, sound, Some(follow_up), over, notify)
    }
}
/// A client without voice never gets here: `closed` says why.
#[cfg(not(feature = "voice"))]
mod sound {
    use super::{AtomicBool, Duration, Gateway, Value};

    #[derive(Default)]
    pub struct FollowUp;
    impl FollowUp {
        pub fn allow(&self, _: Duration) {}
        pub fn end(&self) {}
        pub fn give_back(&self) {}
    }
    pub fn say(_: &Gateway, _: &str, _: &AtomicBool) -> Result<(), String> {
        Ok(())
    }
    pub fn listen(
        _: &Gateway,
        _: &std::path::Path,
        _: &[String],
        _: &FollowUp,
        _: &AtomicBool,
        _: &mut dyn FnMut(Value),
    ) -> Result<(), String> {
        Err("The voice component is unavailable.".into())
    }
}

#[cfg(all(test, feature = "voice"))]
#[path = "callers_tests.rs"]
mod tests;
