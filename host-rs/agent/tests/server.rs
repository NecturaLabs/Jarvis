//! A request that asks a model server, a stand-in on this computer.

mod home;

use std::{
    fs,
    path::Path,
    sync::{Arc, mpsc},
    thread,
    time::{Duration, Instant},
};

use home::{Home, Nowhere};
use jarvis_agent::{
    request::{Jarvis, Mark, Modes, Reply, Wish},
    run::Hears,
    server::Servers,
    tool::Group,
};
use jarvis_model::stand::{Does, KEY, Stand};
use jarvis_operations::{Front, Voice};
use jarvis_services::{Mode, Place, Strata, keys};
use jarvis_system::scope::Stop;
use jarvis_toolbox::Toolbox;
use serde_json::{Map, Value, json};

struct Running {
    stand: Stand,
    _ends: tokio::sync::oneshot::Sender<()>,
}

fn stand(does: Vec<Does>) -> Running {
    let (tell, told) = mpsc::channel();
    let (ends, ended) = tokio::sync::oneshot::channel::<()>();
    thread::spawn(move || {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build();
        runtime.unwrap().block_on(async {
            tell.send(Stand::new(does, 7).await).unwrap();
            let _ = ended.await;
        });
    });
    Running {
        stand: told.recv().unwrap(),
        _ends: ends,
    }
}

fn says(words: &str) -> Does {
    // Whole, as nobody hears it as it comes.
    let message = json!({"role": "assistant", "content": words});
    let said = json!({"choices": [{"message": message, "finish_reason": "stop"}]});
    Does::Says(200, said.to_string())
}

fn no_tools(_: &Map<String, Value>, _: &Place, _: &str) -> Vec<Box<dyn Group>> {
    Vec::new()
}

struct Stays;

impl Modes for Stays {
    fn current(&self) -> Mode {
        Mode::Normal
    }

    fn switch(&self, _: Mode, _: &dyn Fn(&str), _: &Mark<'_>) -> Result<(), String> {
        Err("not here".into())
    }
}

struct Quiet;

impl Hears for Quiet {}

/// A home whose server has its key.
fn home(settings: &str) -> Home {
    let home = Home::new(settings);
    let read = home.place.settings().unwrap().values;
    let strata = Strata::read(&read, Mode::Normal).unwrap();
    keys::keep(KEY, &strata, &home.place).unwrap();
    home
}

fn here(address: &str) -> Home {
    let home = Home::new(&format!("[model]\nbase_url = \"{address}\"\n"));
    let file = Path::new(&home.place.state).join("strata.env");
    let strata = Strata::read(&home.place.settings().unwrap().values, Mode::Normal).unwrap();
    keys::ensure(&strata, &home.place).unwrap();
    let made = fs::read_to_string(&file).unwrap();
    let name = made.split('=').next().unwrap();
    fs::write(&file, format!("{name}={KEY}\n")).unwrap();
    home
}

fn ask(home: &Home, stop: &Stop) -> Reply {
    let mut settings = home.place.settings().unwrap().values;
    let servers = Servers::of(&mut settings, &home.place).unwrap();
    let place = jarvis_toolbox::Place::here("/nonexistent", Some(Arc::new(|_: &str| {})));
    let jarvis = Jarvis {
        front: Front::Ask,
        place: &home.place,
        settings: &settings,
        version: "1",
        part: "part".into(),
        toolbox: Arc::new(Toolbox::new(place, Arc::new(Nowhere::default())).unwrap()),
        groups: &no_tools,
        models: &|setup, request| servers.asks(setup, request),
        modes: &Stays,
        voice: Voice::default(),
        logs: None,
    };
    let mut talk = jarvis.talk().unwrap();
    jarvis
        .answer(&mut talk, &Wish::of("Hello."), &Quiet, stop)
        .unwrap()
}

#[test]
fn a_request_is_answered_by_the_server_of_the_settings() {
    let running = stand(vec![says("Good evening.")]);
    let home = here(&running.stand.address());
    let reply = ask(&home, &Stop::default());
    assert_eq!(
        (&*reply.text, reply.outcome),
        ("Good evening.", "completed")
    );
    let asked = &running.stand.asked()[0];
    let words = asked["messages"].as_array().unwrap().last().unwrap();
    assert!(words.to_string().contains("Hello."), "{words}");
}

#[test]
fn a_stop_reaches_the_server_at_once() {
    let running = stand(vec![Does::Hangs(String::new())]);
    let home = here(&running.stand.address());
    let stop = Stop::default();
    let took = thread::scope(|scope| {
        let request = scope.spawn(|| ask(&home, &stop));
        while running.stand.asked().is_empty() {
            thread::sleep(Duration::from_millis(5));
        }
        let begun = Instant::now();
        stop.set();
        assert_eq!(request.join().unwrap().outcome, "stopped");
        begun.elapsed()
    });
    assert!(took < Duration::from_secs(3), "{took:?}");
    while running.stand.left() == 0 {
        thread::sleep(Duration::from_millis(5));
    }
}

#[test]
fn what_a_server_elsewhere_serves_goes_over_the_settings() {
    let running = stand(vec![says("Hi.")]);
    let model = json!({"id": "own-model", "context_length": 40000, "status": {"value": "loaded"}});
    running
        .stand
        .lists(200, &json!({"data": [model]}).to_string());
    let address = running.stand.address();
    let address = address.trim_end_matches("/v1");
    let home = home(&format!(
        "[strata]\nmode = \"remote\"\nurl = \"{address}\"\nallow_plain_http = true\n"
    ));
    assert_eq!(ask(&home, &Stop::default()).text, "Hi.");
    assert_eq!(running.stand.asked()[0]["model"], "own-model");
}

#[test]
fn without_a_key_nothing_is_asked() {
    let home = Home::new("");
    let mut settings = home.place.settings().unwrap().values;
    let why = Servers::of(&mut settings, &home.place).err().unwrap();
    assert!(why.contains("jarvisctl setup"), "{why}");
}
