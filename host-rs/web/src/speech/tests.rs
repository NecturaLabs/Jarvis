use std::sync::atomic::AtomicBool;

use tempfile::TempDir;
use tokio::{net::UnixListener, sync::Notify, time::sleep};

use super::*;

const SESSION: &str = "20261223-101112-abcdef";

/// A speech process and the server that asks it.
struct Server {
    home: TempDir,
    speech: Arc<Speech>,
}

/// What a test says of the work of a model.
#[derive(Default)]
struct Model {
    /// How often it has begun.
    began: AtomicU64,
    /// It goes on, whatever it is told, until this is set.
    is_done: AtomicBool,
    more: Notify,
}

impl Model {
    async fn has_begun(&self, times: u64) {
        while self.began.load(Ordering::SeqCst) < times {
            self.more.notified().await;
        }
    }

    /// Says that it is alive for as long as it works.
    async fn works(&self, line: &mut Talk, id: &Value) {
        self.began.fetch_add(1, Ordering::SeqCst);
        self.more.notify_waiters();
        while !self.is_done.load(Ordering::SeqCst) {
            let _ = line.say(json!({"id": id, "alive": true}), &[]).await;
            sleep(Duration::from_millis(500)).await;
        }
    }
}

impl Server {
    fn new() -> Self {
        let home = TempDir::new().unwrap();
        std::fs::create_dir_all(home.path().join("models/voices/kokoro")).unwrap();
        let told = Told {
            socket: home.path().join("speech.sock"),
            models: home.path().join("models"),
            audio: json!({"voice": USUAL, "fallback_voice": "", "bluetts": {}, "pockettts": {}}),
        };
        // The Python server is gone: no reply is spoken while it is written.
        let (link, _) = Link::pair();
        let speech = Speech::new(told, home.path().join("profiles"), Arc::new(link));
        Self { home, speech }
    }

    /// Runs a process that does `talks` with each connection.
    fn runs<F: Future<Output = ()> + Send + 'static>(
        &self,
        talks: impl Fn(Talk) -> F + Send + 'static,
    ) {
        let listener = UnixListener::bind(self.home.path().join("speech.sock")).unwrap();
        tokio::spawn(async move {
            while let Ok((socket, _)) = listener.accept().await {
                let mut line = Talk::from(socket);
                line.answer().await.unwrap();
                let hello = json!({"hello": "jarvis-speech", "version": 1});
                line.say(hello, &[]).await.unwrap();
                tokio::spawn(talks(line));
            }
        });
    }

    /// Runs one whose work is `model`.
    fn works(&self, model: &Arc<Model>) {
        let model = Arc::clone(model);
        self.runs(move |mut line| {
            let model = Arc::clone(&model);
            async move {
                while let Ok((said, _)) = line.answer().await {
                    let id = said["id"].clone();
                    let opens = said["do"] == "listen" || said["do"] == "wake";
                    if !opens && said.get("end") != Some(&true.into()) {
                        continue;
                    }
                    model.works(&mut line, &id).await;
                    let last = json!({"id": id, "error": "stopped"});
                    let _ = line.say(last, &[]).await;
                }
            }
        });
    }

    /// Runs one that speaks a sentence at each of `rates`.
    fn speaks(&self, rates: &'static [u32]) {
        self.runs(move |mut line| async move {
            while let Ok((said, _)) = line.answer().await {
                let id = said["id"].clone();
                if said.get("end") != Some(&true.into()) {
                    continue;
                }
                for rate in rates {
                    let sound = json!({"id": id, "rate": rate});
                    line.say(sound, &[1, 2, 3, 4]).await.unwrap();
                    line.say(json!({"id": id, "said": 5}), &[]).await.unwrap();
                }
                line.say(json!({"id": id, "done": true}), &[])
                    .await
                    .unwrap();
            }
        });
    }

    fn asks(&self, account: &str, ask: Ask) -> Talk {
        asks(Some(&self.speech), account, ask)
    }

    /// All the events of a reply read aloud.
    async fn events(&self) -> Vec<Value> {
        let mut line = self.asks("one", reply(true));
        assert_eq!(line.answer().await.unwrap().0, json!({"ready": true}));
        line.give(b"One. Two.").await.unwrap();
        let mut told = Vec::new();
        loop {
            let (about, piece) = line.answer().await.unwrap();
            if about.get("over").is_some() {
                break;
            }
            told.extend_from_slice(&piece);
        }
        let told = String::from_utf8(told).unwrap();
        told.lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect()
    }
}

fn asks(speech: Option<&Arc<Speech>>, account: &str, ask: Ask) -> Talk {
    let asker = Asker {
        request: "r".to_owned(),
        account: account.to_owned(),
    };
    talk(speech, asker, ask).unwrap()
}

fn text() -> Ask {
    Ask::Speak {
        text: "Hello.".to_owned(),
        opus: false,
    }
}

fn reply(streams: bool) -> Ask {
    Ask::Reply {
        session: SESSION.to_owned(),
        streams,
        opus: false,
    }
}

const fn dictation() -> Ask {
    Ask::Dictation {
        ends_by_itself: false,
        keeps: false,
    }
}

/// With what status it is refused, or 200.
async fn status(mut line: Talk) -> u64 {
    let (about, _) = line.answer().await.unwrap();
    about
        .get("status")
        .map_or(200, |status| status.as_u64().unwrap())
}

#[tokio::test]
async fn each_thing_has_its_own_words_without_speech() {
    let sample = || Ask::Sample {
        voice: "bluetts:own".to_owned(),
    };
    for (ask, why) in [
        (text(), GATEWAY.at("no_voice")),
        (Ask::Hear, VOICE.at("none")),
        (sample(), VOICE.at("no_samples")),
        (reply(false), VOICE.at("no_reply")),
        (dictation(), GATEWAY.at("no_speech")),
        (Ask::WakeEar, GATEWAY.at("no_speech")),
    ] {
        let (about, _) = asks(None, "one", ask).answer().await.unwrap();
        assert_eq!(about, json!({"status": 404, "why": why.words()}));
    }
}

#[tokio::test(start_paused = true)]
async fn a_process_that_is_not_there_is_told_and_nobody_waits_long() {
    let server = Server::new();
    let began = Instant::now();
    for (ask, code, why) in [
        (text(), 503, GATEWAY.at("unspoken")),
        (dictation(), 503, VOICE.at("no_listening")),
        (Ask::WakeEar, 503, VOICE.at("no_waiting")),
    ] {
        let (about, _) = server.asks("one", ask).answer().await.unwrap();
        assert_eq!(about, json!({"status": code, "why": why.words()}));
    }
    assert!(began.elapsed() < Duration::from_secs(12));
    let mut hears = server.asks("one", Ask::Hear);
    hears.give(&sound::wav(&[0; 16_000], 16_000)).await.unwrap();
    let (about, _) = hears.answer().await.unwrap();
    assert_eq!(about["status"], 422);
    let [last] = &server.events().await[..] else {
        panic!("there is more than how it ended")
    };
    assert_eq!(last["error"], VOICE.at("unspoken").words());
}

#[tokio::test(start_paused = true)]
async fn a_place_is_free_again_when_the_work_ends_and_not_when_its_asker_leaves() {
    for ask in [text, dictation, || Ask::WakeEar] {
        let (server, model) = (Server::new(), Arc::new(Model::default()));
        server.works(&model);
        let first = server.asks("one", ask());
        model.has_begun(1).await;
        assert_eq!(status(server.asks("one", ask())).await, 429);
        drop(first);
        sleep(Duration::from_secs(2)).await;
        assert_eq!(status(server.asks("one", ask())).await, 429);
        let other = server.asks("two", ask());
        model.has_begun(2).await;
        model.is_done.store(true, Ordering::SeqCst);
        assert_eq!(status(other).await, 503);
        sleep(Duration::from_secs(1)).await;
        assert_eq!(status(server.asks("one", ask())).await, 503);
        assert_eq!(model.began.load(Ordering::SeqCst), 3);
    }
}

#[tokio::test(start_paused = true)]
async fn work_that_does_not_stop_is_left_behind_for_a_few_accounts_only() {
    let (server, model) = (Server::new(), Arc::new(Model::default()));
    server.works(&model);
    let leavers: Vec<_> = (0..4)
        .map(|number| server.asks(&number.to_string(), text()))
        .collect();
    model.has_begun(4).await;
    drop(leavers);
    sleep(LEFT - Duration::from_secs(5)).await;
    let waits = server.asks("waits", text());
    model.has_begun(5).await;
    sleep(Duration::from_secs(10)).await;
    assert_eq!(
        status(server.asks("more", text())).await,
        429,
        "four are left"
    );
    assert_eq!(status(server.asks("0", text())).await, 429);
    model.is_done.store(true, Ordering::SeqCst);
    assert_eq!(status(waits).await, 503);
    sleep(Duration::from_secs(1)).await;
    for who in ["more", "0"] {
        assert_eq!(status(server.asks(who, text())).await, 503);
    }
    assert_eq!(model.began.load(Ordering::SeqCst), 7);
}

#[tokio::test]
async fn a_reply_is_kept_as_one_recording_when_its_sentences_can_be_joined() {
    let kept = |server: &Server| {
        let folder = server.home.path().join("profiles/one/state/jarvis/speech");
        std::fs::read_dir(folder.join(SESSION)).map_or(0, |files| files.count())
    };
    let server = Server::new();
    server.speaks(&[1000, 1000]);
    let events = server.events().await;
    let types: Vec<_> = events.iter().map(|event| &event["type"]).collect();
    assert_eq!(types, ["audio", "audio", "done"]);
    assert_eq!([&events[0]["seq"], &events[1]["seq"]], [0, 1]);
    assert_eq!(kept(&server), 1);
    let [whole, _] = &server.events().await[..] else {
        panic!("it is one recording")
    };
    assert_eq!(whole["whole"], true);
    let pause = vec![0; (1000.0 * PAUSE) as usize * 2];
    let sound = [&[1, 2, 3, 4], &pause[..], &[1, 2, 3, 4]].concat();
    let data = STANDARD.decode(whole["data"].as_str().unwrap()).unwrap();
    assert_eq!(data, sound::wav(&sound, 1000));

    let server = Server::new();
    server.speaks(&[1000, 2000]);
    assert_eq!(server.events().await.len(), 3);
    assert_eq!(kept(&server), 0, "one recording has one rate");
}

/// The speech process leaves who does not take its sound (`WRITE_S` in `speechproc/wire.py`).
#[tokio::test(start_paused = true)]
async fn a_page_that_takes_a_reply_slowly_hears_all_of_it() {
    const PATIENCE: Duration = Duration::from_secs(10);
    let server = Server::new();
    server.runs(|mut line| async move {
        while let Ok((said, _)) = line.answer().await {
            let id = said["id"].clone();
            if said.get("end") != Some(&true.into()) {
                continue;
            }
            let sound = vec![1; jarvis_speech::MOST_BYTES];
            for _ in 0..4 {
                let about = json!({"id": id, "rate": 24_000});
                let Ok(Ok(())) = timeout(PATIENCE, line.say(about, &sound)).await else {
                    return;
                };
                let said = line.say(json!({"id": id, "said": 5}), &[]);
                let Ok(Ok(())) = timeout(PATIENCE, said).await else {
                    return;
                };
            }
            let _ = line.say(json!({"id": id, "done": true}), &[]).await;
        }
    });
    let mut line = server.asks("one", reply(true));
    line.answer().await.unwrap();
    line.give(b"One. Two. Three. Four.").await.unwrap();
    let mut told = Vec::new();
    loop {
        let (about, piece) = line.answer().await.unwrap();
        if about.get("over").is_some() {
            break;
        }
        if about.get("event").is_some() {
            sleep(PATIENCE * 2).await;
        }
        told.extend_from_slice(&piece);
    }
    let told = String::from_utf8(told).unwrap();
    let types: Vec<_> = told
        .lines()
        .map(|line| serde_json::from_str::<Value>(line).unwrap()["type"].clone())
        .collect();
    assert_eq!(types, ["audio", "audio", "audio", "audio", "done"]);
}

#[tokio::test]
async fn a_long_sound_is_told_as_a_short_one() {
    let server = Server::new();
    let (mine, mut line) = Talk::pair().unwrap();
    let mut work = Work {
        speech: Arc::clone(&server.speech),
        asker: Asker {
            request: String::new(),
            account: String::new(),
        },
        profile: PathBuf::new(),
        line: mine,
    };
    for size in [0, 1, 2, 3, ENCODED_AT_ONCE, ENCODED_AT_ONCE * 2 + 1] {
        let sound = Bytes::from(vec![7; size]);
        let (_, told) = tokio::join!(work.audio(3, &sound, false, size == 2), async {
            let (about, _) = line.answer().await.unwrap();
            let mut told = Vec::new();
            while told.len() < about["event"].as_u64().unwrap() as usize {
                told.extend_from_slice(&line.answer().await.unwrap().1);
            }
            told
        });
        let data = STANDARD.encode(&sound);
        let mut about = json!({"type": "audio", "seq": 3, "mime": WAV, "data": data});
        if size == 2 {
            about["whole"] = true.into();
        }
        assert_eq!(told, event(about), "{size}");
    }
}

#[test]
fn a_model_is_given_only_as_it_was_released() {
    let home = TempDir::new().unwrap();
    let file = home.path().join("model");
    let digest = hex(&sha256(b"a model"));
    assert!(released(&file, &digest).is_none());
    std::fs::write(&file, b"another").unwrap();
    assert!(released(&file, &digest).is_none());
    std::fs::write(&file, b"a model").unwrap();
    assert_eq!(
        released(&file, &digest),
        Some((b"a model".to_vec(), digest))
    );
}
