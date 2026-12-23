use std::{os::unix::fs::MetadataExt as _, sync::atomic::AtomicUsize};

use tempfile::TempDir;
use tokio::{net::UnixListener, task::JoinHandle};

use super::*;

struct Process(TempDir);

impl Process {
    fn new() -> Self {
        Self(TempDir::new().unwrap())
    }

    fn socket(&self) -> PathBuf {
        self.0.path().join("speech.sock")
    }

    fn client(&self) -> Arc<Client> {
        Client::new(self.socket(), "web", Path::new("/models"), &json!({}))
    }

    /// Runs one that greets each connection and then does `talks` with it.
    fn runs<F: Future<Output = ()> + Send + 'static>(
        &self,
        talks: impl Fn(Talk) -> F + Send + 'static,
    ) -> JoinHandle<()> {
        let _ = std::fs::remove_file(self.socket());
        let listener = UnixListener::bind(self.socket()).unwrap();
        tokio::spawn(async move {
            let mut open = tokio::task::JoinSet::new();
            loop {
                let (socket, _) = listener.accept().await.unwrap();
                let mut talk = Talk::from(socket);
                let (hello, _) = talk.answer().await.unwrap();
                assert_eq!(hello["as"], "web");
                let back = json!({"hello": NAME, "version": VERSION});
                talk.say(back, &[]).await.unwrap();
                open.spawn(talks(talk)); // they end with this one
            }
        })
    }
}

/// Answers each message with what `says` makes of it, about the same request.
async fn answers(mut talk: Talk, says: impl Fn(&Value, &[u8]) -> Vec<(Value, Vec<u8>)>) {
    let mut id = Value::Null;
    while let Ok((said, sound)) = talk.answer().await {
        id = said.get("id").unwrap_or(&id).clone();
        for (mut words, sound) in says(&said, &sound) {
            if words.get("id").is_none() {
                words["id"] = id.clone();
            }
            if talk.say(words, &sound).await.is_err() {
                return;
            }
        }
    }
}

fn done(about: Value) -> Vec<(Value, Vec<u8>)> {
    let mut about = about;
    about["done"] = true.into();
    vec![(about, Vec::new())]
}

fn names(names: &[&str]) -> Vec<String> {
    names.iter().map(|name| (*name).to_owned()).collect()
}

#[tokio::test]
async fn names_are_asked_fifty_at_a_time_and_cut() {
    let process = Process::new();
    let asked = Arc::new(AtomicUsize::new(0));
    let counted = Arc::clone(&asked);
    let _runs = process.runs(move |talk| {
        let counted = Arc::clone(&counted);
        answers(talk, move |said, _| {
            counted.fetch_add(1, Ordering::Relaxed);
            let names = said["names"].as_array().unwrap();
            assert!(names.len() <= NAMES_AT_ONCE);
            let sounds = names.iter().map(|name| name.as_str().unwrap().len());
            done(json!({"sounds": sounds.map(|n| n.to_string()).collect::<Vec<_>>()}))
        })
    });
    let client = process.client();
    let mut asks = vec!["ab".to_owned(); NAMES_AT_ONCE];
    asks.push("c".repeat(LONGEST_NAME + 5));
    let sounds = client.sounds(&asks).await;
    assert_eq!(sounds.len(), asks.len());
    assert_eq!(sounds[0].as_deref(), Some("2"));
    assert_eq!(sounds.last().unwrap(), &Some(LONGEST_NAME.to_string()));
    assert_eq!(asked.load(Ordering::Relaxed), 2);
    assert_eq!(
        client.state().idle.len(),
        1,
        "the same connection does both"
    );
}

#[tokio::test]
async fn names_have_no_sounds_without_a_process_that_makes_sense() {
    let process = Process::new();
    let client = process.client();
    let began = std::time::Instant::now();
    assert_eq!(client.sounds(&names(&["Neil"])).await, [None]);
    assert!(
        began.elapsed() < Duration::from_secs(1),
        "nobody waits for one"
    );
    for nonsense in [
        json!({"done": true}),
        json!({"done": true, "sounds": "nil"}),
        json!({"done": true, "sounds": ["a", "b"]}),
        json!({"error": "failed"}),
        json!({"id": 99, "done": true, "sounds": ["a"]}),
    ] {
        let runs = process.runs(move |talk| {
            let nonsense = nonsense.clone();
            answers(talk, move |_, _| vec![(nonsense.clone(), Vec::new())])
        });
        assert_eq!(process.client().sounds(&names(&["Neil"])).await, [None]);
        runs.abort();
    }
}

#[tokio::test]
async fn the_sound_of_a_video_is_heard_whole() {
    let process = Process::new();
    let _runs = process.runs(|talk| {
        let came = std::sync::Mutex::new(0);
        answers(talk, move |said, sound| {
            let mut came = came.lock().unwrap();
            *came += sound.len();
            assert!(said.get("do").is_none() || said["video_s"] == 30.5);
            match said.get("end") {
                Some(_) => done(json!({"words": format!("{came} bytes")})),
                None => Vec::new(),
            }
        })
    });
    let client = process.client();
    let sound = vec![1; MOST_BYTES + 2];
    let words = client.hear_video(&sound, 30.5).await;
    assert_eq!(words, Ok(format!("{} bytes", MOST_BYTES + 2)));

    let _runs = process.runs(|talk| {
        answers(talk, |said, _| match said.get("end") {
            Some(_) => vec![(json!({"error": "hearing"}), Vec::new())],
            None => Vec::new(),
        })
    });
    let failed = process.client().hear_video(&sound, 1.0).await;
    assert_eq!(failed, Err(Failed::Hearing));
}

#[tokio::test(start_paused = true)]
async fn a_process_that_says_nothing_is_given_up() {
    let process = Process::new();
    let _runs = process.runs(|mut talk| async move { while talk.answer().await.is_ok() {} });
    let client = process.client();
    let began = Instant::now();
    assert_eq!(client.sounds(&names(&["Neil"])).await, [None]);
    assert!(began.elapsed() <= SOUNDING + Duration::from_millis(5));
    let began = Instant::now();
    let failed = client.listen(false).await.err();
    assert_eq!(failed, Some(Failed::Down("silent")));
    assert_eq!(began.elapsed().as_secs(), request::SILENT.as_secs());
    assert!(
        client.state().idle.is_empty(),
        "no other request gets its connection"
    );
}

#[tokio::test]
async fn a_strange_process_and_another_version_do_nothing() {
    for (says, kind) in [
        ("{\"hello\":\"else\",\"version\":1}\n", "a-stranger"),
        (
            "{\"hello\":\"jarvis-speech\",\"version\":2}\n",
            "a-stranger",
        ),
        ("{\"error\":\"version\",\"version\":2}\n", "another-version"),
        ("{\"error\":\"busy\"}\n", "busy"),
        ("no json\n", "a-stranger"),
        ("", "a-stranger"),
    ] {
        let process = Process::new();
        let listener = UnixListener::bind(process.socket()).unwrap();
        let speaks = tokio::spawn(async move {
            use tokio::io::AsyncWriteExt as _;
            loop {
                let (mut socket, _) = listener.accept().await.unwrap();
                socket.write_all(says.as_bytes()).await.unwrap();
            }
        });
        let client = process.client();
        client.state().there -= RECENT;
        assert_eq!(
            client.listen(false).await.err(),
            Some(Failed::Down(kind)),
            "{says}"
        );
        speaks.abort();
    }
}

#[tokio::test]
async fn another_users_process_is_told_nothing() {
    let process = Process::new();
    let listener = UnixListener::bind(process.socket()).unwrap();
    let mut client = process.client();
    Arc::get_mut(&mut client).unwrap().user += 1; // the process is another's than this one
    let (failed, (socket, _)) =
        tokio::join!(client.connect(), async { listener.accept().await.unwrap() });
    assert_eq!(failed.err(), Some(Failed::Down("a-stranger")));
    assert!(
        Talk::from(socket).answer().await.is_err(),
        "it heard a hello"
    );
}

#[tokio::test(start_paused = true)]
async fn a_request_waits_for_a_process_that_was_there_a_moment_ago_and_for_no_other() {
    let process = Process::new();
    let client = process.client();
    let began = Instant::now();
    assert_eq!(
        client.listen(false).await.err(),
        Some(Failed::Down("not-there"))
    );
    assert!((COMING..COMING + RETRY * 2).contains(&began.elapsed()));
    tokio::time::sleep(RECENT).await;
    let began = Instant::now();
    assert_eq!(
        client.listen(false).await.err(),
        Some(Failed::Down("not-there"))
    );
    assert_eq!(began.elapsed(), Duration::ZERO);
}

/// A process that hears how much sound it got, and goes away after `messages` of them.
async fn counts(talk: Talk, messages: usize) {
    let heard = AtomicUsize::new(0);
    let count = AtomicUsize::new(0);
    let counted = answers(talk, |said, sound| {
        assert!(count.fetch_add(1, Ordering::Relaxed) < messages, "gone");
        let size = heard.fetch_add(sound.len(), Ordering::Relaxed) + sound.len();
        if said.get("do").is_some() {
            return vec![(json!({"ready": true}), Vec::new())];
        }
        if said.get("end").is_some() {
            return done(json!({"words": format!("{size} heard")}));
        }
        vec![(
            json!({"heard": true, "words": "", "ended": size > 9}),
            Vec::new(),
        )]
    });
    counted.await;
}

#[tokio::test]
async fn a_dictation_goes_on_with_the_process_that_comes_back() {
    let process = Process::new();
    let runs = process.runs(|talk| counts(talk, 9));
    let client = process.client();
    let mut listening = client.listen(false).await.unwrap();
    listening.add(b"sound");
    assert_eq!(listening.hear().await, Ok(Heard::default()));
    runs.abort();
    let _ = runs.await;
    let _runs = process.runs(|talk| counts(talk, 9));
    listening.add(b" more");
    let heard = listening.hear().await.unwrap();
    assert!(heard.ended);
    assert_eq!(listening.finish().await.unwrap(), "10 heard");
    assert_eq!(listening.recording(), b"sound more");
    assert!(listening.request.is_over());
}

#[tokio::test(start_paused = true)]
async fn a_dictation_ends_when_the_process_stays_away_or_ends_again() {
    let process = Process::new();
    let runs = process.runs(|talk| counts(talk, 1));
    let client = process.client();
    let mut listening = client.listen(false).await.unwrap();
    listening.add(b"sound");
    assert_eq!(listening.hear().await, Err(Failed::Lost));
    let mut listening = client.listen(false).await.unwrap();
    let mut ear = client.wait_for_its_name().await.unwrap();
    runs.abort();
    let _ = runs.await;
    let began = Instant::now();
    listening.add(b"sound");
    assert_eq!(listening.hear().await, Err(Failed::Down("not-there")));
    assert!(began.elapsed() < COMING + RETRY * 2);
    assert_eq!(ear.heard(b"sound").await, Err(Failed::Down("not-there")));
}

#[tokio::test]
async fn what_waits_for_its_name_begins_again() {
    let process = Process::new();
    let hears = |talk| {
        answers(talk, |said, sound| {
            let about = match (said.get("do"), sound) {
                (Some(_), _) => json!({"ready": true}),
                (_, b"jarvis") => json!({"heard": true, "frame": 2, "phrase": "hey jarvis"}),
                _ => json!({"heard": true}),
            };
            vec![(about, Vec::new())]
        })
    };
    let runs = process.runs(hears);
    let client = process.client();
    let mut ear = client.wait_for_its_name().await.unwrap();
    assert_eq!(ear.heard(b"sound").await, Ok(None));
    runs.abort();
    let _ = runs.await;
    let _runs = process.runs(hears);
    let wake = ear.heard(b"jarvis").await.unwrap().unwrap();
    assert_eq!((wake.frame, &*wake.phrase), (2, "hey jarvis"));
}

/// Reads each text as `says`, and tells when it is stopped.
fn reads(process: &Process, says: Vec<(Value, Vec<u8>)>) -> JoinHandle<()> {
    process.runs(move |talk| {
        let says = says.clone();
        answers(talk, move |said, _| match said {
            said if said.get("end").is_some() => says.clone(),
            said if said.get("cancel").is_some() => {
                vec![(json!({"error": "stopped"}), Vec::new())]
            }
            _ => Vec::new(),
        })
    })
}

#[tokio::test]
async fn a_text_comes_back_sentence_by_sentence() {
    let process = Process::new();
    let sound = |words: &str| (json!({"rate": 24000}), words.as_bytes().to_vec());
    let said = |count: u64| (json!({"said": count}), Vec::new());
    let end = (json!({"done": true}), Vec::new());
    let says = vec![
        sound("on"),
        (json!({"alive": true}), Vec::new()),
        sound("e "),
        said(4),
        sound("two "),
        said(5),
        end.clone(),
    ];
    let runs = reads(&process, says);
    let client = process.client();
    let mut reading = client.read("One. Two.", "a", "b", false).await.unwrap();
    let mut heard = Vec::new();
    while let Some(sentence) = reading.next().await.unwrap() {
        assert_eq!(sentence.rate, 24000);
        heard.push((sentence.pcm, sentence.said));
    }
    assert_eq!(heard, [(b"one ".to_vec(), 4), (b"two ".to_vec(), 5)]);
    assert_eq!(reading.next().await, Ok(None));
    runs.abort();
    let _ = runs.await;

    for (says, failed) in [
        (vec![said(4)], Failed::Down("a-stranger")),
        (vec![sound("a"), end], Failed::Down("a-stranger")),
        (
            vec![(json!({"rate": 0}), b"a".to_vec())],
            Failed::Down("a-stranger"),
        ),
        (
            vec![(json!({"rate": 24000}), Vec::new())],
            Failed::Down("a-stranger"),
        ),
        (
            vec![(json!({"error": "nothing"}), Vec::new())],
            Failed::Nothing,
        ),
        (
            vec![(json!({"error": "voice"}), Vec::new())],
            Failed::Unable("voice".into()),
        ),
    ] {
        let runs = reads(&process, says);
        let mut reading = client.read("One.", "a", "b", true).await.unwrap();
        assert_eq!(reading.next().await, Err(failed));
        runs.abort();
        let _ = runs.await;
    }
}

#[tokio::test(start_paused = true)]
async fn a_stopped_request_gives_its_connection_back_once_it_has_ended() {
    let process = Process::new();
    let runs = reads(&process, Vec::new());
    let client = process.client();
    let mut reading = client.read("One.", "a", "", false).await.unwrap();
    assert!(
        timeout(Duration::from_secs(1), reading.next())
            .await
            .is_err()
    );
    assert!(reading.request.stop(Duration::from_secs(1)).await);
    assert_eq!(client.state().idle.len(), 1);
    runs.abort();
    let _ = runs.await;

    // One that does not stop is waited for again, and its connection is nobody else's.
    let _runs = process.runs(|mut talk| async move {
        while talk.answer().await.is_ok() {
            sleep(Duration::from_secs(10)).await;
            let _ = talk.say(json!({"id": 2, "alive": true}), &[]).await;
        }
    });
    let mut request = client.hear(b"sound").await.unwrap();
    assert!(!request.stop(Duration::from_secs(1)).await);
    assert!(client.state().idle.is_empty());
    assert!(!request.is_over());
}

#[tokio::test]
async fn voices_are_loaded_again_when_the_process_is_back() {
    let process = Process::new();
    let loaded = Arc::new(Mutex::new(Vec::new()));
    let runs = || {
        let loaded = Arc::clone(&loaded);
        process.runs(move |talk| {
            let loaded = Arc::clone(&loaded);
            answers(talk, move |said, _| {
                let voice = said["voice"].as_str().unwrap().to_owned();
                loaded.lock().unwrap().push(voice.clone());
                match &*voice {
                    "bad" => vec![(json!({"error": "voice"}), Vec::new())],
                    _ => done(json!({})),
                }
            })
        })
    };
    let first = runs();
    let keeps = tokio::spawn(process.client().keep(names(&["bad", "good"])));
    let has = async |count| {
        while loaded.lock().unwrap().len() < count {
            sleep(Duration::from_millis(5)).await;
        }
    };
    timeout(Duration::from_secs(5), has(2)).await.unwrap();
    first.abort();
    let _ = first.await;
    let _second = runs();
    timeout(Duration::from_secs(5), has(4)).await.unwrap();
    assert_eq!(*loaded.lock().unwrap(), ["bad", "good", "bad", "good"]);
    keeps.abort();
}

#[test]
fn this_user_is_who_the_socket_is_of() {
    let folder = TempDir::new().unwrap();
    let owner = std::fs::metadata(folder.path()).unwrap().uid();
    assert_eq!(owner, rustix::process::getuid().as_raw());
}
