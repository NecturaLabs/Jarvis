#[path = "../../../../cli-rs/tests/program/mod.rs"]
mod program;

use std::{
    fs::{self, File},
    path::PathBuf,
    sync::mpsc::{Sender, channel},
    thread,
};

use anyhow::Context as _;
use jarvis_services::Mode;
use jarvis_settings::folders::Folders;
use serde_json::json;
use tempfile::TempDir;

use super::*;
use crate::{
    client::Part,
    stand::{Does, KEY, Stand},
};

const GIB: u64 = 1 << 30;
const CASES: &str = include_str!("../../../../contracts/cases/model_server.json");
/// Long enough for a computer with much to do, and much shorter than what is stopped.
const SOON: Duration = Duration::from_secs(5);

fn cases(part: &str) -> anyhow::Result<Vec<Value>> {
    let cases = serde_json::from_str::<Value>(CASES)?[part].take();
    let cases = cases.as_array().context("the cases are missing")?;
    assert!(!cases.is_empty());
    Ok(cases.clone())
}

/// A stand-in for the model server on a thread of its own, for as long as this is kept.
struct Running {
    stand: Stand,
    _ends: tokio::sync::oneshot::Sender<()>,
}

fn stand(does: impl IntoIterator<Item = Does> + Send + 'static) -> Running {
    let (tell, told) = channel();
    let (ends, ended) = tokio::sync::oneshot::channel::<()>();
    thread::spawn(move || {
        let runtime = runtime::Builder::new_current_thread().enable_all().build();
        runtime.unwrap().block_on(async {
            tell.send(Stand::new(does, 1 << 16).await).unwrap();
            let _ = ended.await;
        });
    });
    Running {
        stand: told.recv().unwrap(),
        _ends: ends,
    }
}

/// A PC with its files in a folder of its own.
struct Pc {
    folder: TempDir,
    place: Place,
    settings: Vec<String>,
    events: Sender<Value>,
    told: std::sync::mpsc::Receiver<Value>,
}

impl Pc {
    fn new(address: &str) -> anyhow::Result<Self> {
        let folder = TempDir::with_prefix("model-")?;
        let own = |name: &str| folder.path().join(name);
        let folders = Folders {
            home: folder.path().to_owned(),
            config: own("config"),
            state: own("state"),
            data: own("data"),
        };
        let mut place = Place::new(&folders, false, &own("python")).context("a place")?;
        place.meminfo = own("meminfo");
        place.cgroups = own("cgroups");
        place.search = own("bin").into();
        fs::create_dir(own("bin"))?;
        let settings = match address.is_empty() {
            true => Vec::new(),
            false => vec![format!("[model]\nbase_url = \"{address}\"")],
        };
        let (events, told) = channel();
        let pc = Self {
            folder,
            place,
            settings,
            events,
            told,
        };
        pc.has_free(100)?;
        pc.systemctl("exit 1")?;
        Ok(pc)
    }

    fn file(&self, name: &str) -> PathBuf {
        self.folder.path().join(name)
    }

    fn has_free(&self, gib: u64) -> std::io::Result<()> {
        let said = format!("MemAvailable: {} kB\n", gib * GIB / 1024);
        fs::write(&self.place.meminfo, said)
    }

    fn systemctl(&self, does: &str) -> std::io::Result<()> {
        let program = self.file("bin/systemctl");
        program::write(&program, format!("#!/bin/sh\n{does}\n").as_bytes(), "700");
        Ok(())
    }

    /// Serves a model of this size, with this vocabulary and template.
    fn serves(
        &self,
        name: &str,
        gib: Option<u64>,
        words: &Value,
        checks: &str,
    ) -> anyhow::Result<PathBuf> {
        let folder = self.file(name);
        fs::create_dir(&folder)?;
        let model = folder.join("model.gguf");
        if let Some(gib) = gib {
            File::create(&model)?.set_len(gib * GIB)?;
        }
        fs::write(folder.join("vocab.json"), words.to_string())?;
        fs::write(folder.join("chat_template.jinja"), checks)?;
        let run = json!({
            "exe": "component:strata-engine",
            "args": ["--native", model],
            "tokenizer": folder,
        });
        fs::write(folder.join("run.json"), run.to_string())?;
        Ok(folder.join("run.json"))
    }

    fn values(&self) -> anyhow::Result<Map<String, Value>> {
        let text = self.settings.join("\n");
        let read = jarvis_settings::parse(
            &text,
            &Folders {
                home: self.folder.path().to_owned(),
                config: self.file("config"),
                state: self.file("state"),
                data: self.file("data"),
            },
        );
        let read = read.map_err(|refused| anyhow::anyhow!(refused.said))?;
        Ok(read.values)
    }

    fn server(&self, mode: Mode) -> anyhow::Result<Server> {
        self.server_at(mode, None)
    }

    /// One at another address than the settings have, as when a name leads elsewhere.
    fn server_at(&self, mode: Mode, elsewhere: Option<&str>) -> anyhow::Result<Server> {
        let mut values = self.values()?;
        let mut strata = Strata::of(&values, mode);
        if let Some(elsewhere) = elsewhere {
            strata.url = elsewhere.to_owned();
        }
        if mode == Mode::Coding {
            // As `jarvis-agent` lays the settings of the mode over the others.
            let own = values["coding"].clone();
            for name in ["temperature", "request_timeout_s"] {
                values["model"][name] = own[name].clone();
            }
            values["model"]["thinking_temperature"] = own["temperature"].clone();
        }
        let events = self.events.clone();
        let audit = move |name: &str, event: Map<String, Value>| {
            let _ = events.send(json!([name, event]));
        };
        let server = Server::of(
            &values,
            strata,
            KEY.to_owned(),
            &self.place,
            Arc::new(audit),
        );
        server.map_err(anyhow::Error::msg)
    }
}

fn question(body: Value) -> Question {
    Question::of_engine(body, Duration::from_secs(60))
}

fn hi() -> Question {
    question(json!({"messages": [{"role": "user", "content": "Hi"}], "stream": true}))
}

fn whole(words: &str) -> Does {
    let event = json!({"choices": [{"delta": {"content": words}, "finish_reason": "stop"}]});
    Does::Says(200, format!("data: {event}\n\ndata: [DONE]\n\n"))
}

fn asks(server: &Server, question: Question) -> Result<Value, Fault> {
    let said = server.ask(question, &mut |_| (), &Stop::default());
    said.map(|said| said["content"].clone())
}

#[test]
fn the_beginning_of_the_prompt_is_marked_as_in_python() -> anyhow::Result<()> {
    let running = stand(vec![whole("Hi"); cases("marks")?.len()]);
    let server = Pc::new(&running.stand.address())?.server(Mode::Normal)?;
    for case in cases("marks")? {
        let body = json!({"messages": case["messages"], "tools": case["tools"], "stream": true});
        asks(&server, question(body)).unwrap();
        let asked = running.stand.asked();
        let mark = asked.last().unwrap().get("strata_prefix");
        assert_eq!(mark.unwrap_or(&Value::Null), &case["mark"], "{case}");
    }
    Ok(())
}

#[test]
fn the_openers_are_made_less_likely_as_in_python() -> anyhow::Result<()> {
    for case in cases("openers")? {
        let folder = TempDir::with_prefix("words-")?;
        if let Some(words) = case["vocabulary"].as_str() {
            fs::write(folder.path().join("vocab.json"), words)?;
        }
        assert_eq!(
            Value::from(openers::bias(folder.path())),
            case["bias"],
            "{case}"
        );
    }
    Ok(())
}

#[test]
fn what_the_server_serves_is_read_as_in_python() -> anyhow::Result<()> {
    let running = stand([]);
    let server = Pc::new(&running.stand.address())?.server(Mode::Normal)?;
    for case in cases("seen")? {
        let said = case["said"].as_str().context("words")?;
        running
            .stand
            .lists(case["status"].as_u64().context("a status")?, said);
        let seen = server.seen();
        let seen = json!({
            "is_there": seen.is_there, "state": seen.state, "name": seen.name,
            "context": seen.context, "pictures": seen.pictures,
        });
        assert_eq!(seen, case["seen"], "{case}");
        assert_eq!(json!(server.is_loaded()), case["is_loaded"], "{case}");
    }
    Ok(())
}

/// No computer has this address.
const NOBODYS: &str = "192.0.2.1";

/// An address of this PC where nobody listens.
fn nowhere() -> anyhow::Result<String> {
    let free = std::net::TcpListener::bind("127.0.0.1:0")?;
    Ok(format!("http://{}/v1", free.local_addr()?))
}

fn far(address: &str) -> Vec<String> {
    let address = address.trim_end_matches("/v1");
    vec![format!(
        "[strata]\nmode = \"remote\"\nurl = \"{address}\"\nallow_plain_http = true"
    )]
}

#[test]
fn why_there_is_no_answer_is_said_as_in_python() -> anyhow::Result<()> {
    for case in cases("failures")? {
        let does = case["status"]
            .as_u64()
            .map(|status| Does::Says(status, case["said"].as_str().unwrap_or_default().to_owned()));
        let running = stand(does.clone());
        running.stand.lists(200, "{\"data\": []}");
        let address = match does {
            Some(_) => running.stand.address(),
            None => nowhere()?,
        };
        let mut pc = Pc::new(&address)?;
        if case["remote"] == true {
            pc.settings = far(&address);
        } else {
            let size = case.get("file").map_or(Some(1), Value::as_u64);
            let run = pc.serves("normal", size, &json!({}), "")?;
            pc.settings.push(format!("[strata]\nrun_config = {run:?}"));
        }
        pc.has_free(case["free"].as_u64().unwrap_or(100))?;
        if case["off"] == true {
            pc.systemctl("printf 'LoadState=loaded\\nActiveState=inactive\\n'")?;
        }
        let mut asked = question(json!({"messages": []}));
        if case["loads"] == true {
            asked = asked.loading(Duration::from_secs(1));
        }
        let fault = asks(&pc.server(Mode::Normal)?, asked).unwrap_err();

        let file = pc.file("normal/model.gguf");
        let kept = case["kept"].as_str().context("words")?;
        let kept = kept.replace("FILE", file.to_str().context("a path")?);
        assert!(fault.text.starts_with(&kept), "{fault:?} {case}");
        assert_eq!(json!(fault.said()), case["words"], "{case}");
        let told = fault.failed().told();
        assert_eq!(
            told.get("passing").unwrap_or(&Value::Null),
            &case["passing"],
            "{case}"
        );
        if let Kind::TooLong(tokens) = fault.kind {
            assert_eq!(tokens, case["prompt_tokens"].as_u64(), "{case}");
        }
        let is_refused = kept.starts_with("not enough free memory");
        let events: Vec<_> = pc.told.try_iter().collect();
        assert_eq!(events.len(), usize::from(is_refused), "{case}");
        if is_refused {
            assert_eq!(events[0][0], "ram_refused");
            assert_eq!(events[0][1]["where"], "model load");
            assert_eq!(
                running.stand.asked().len(),
                0,
                "a load that has no room is never asked for"
            );
        }
    }
    Ok(())
}

#[test]
fn a_model_that_is_in_memory_needs_no_more_room() -> anyhow::Result<()> {
    let running = stand([whole("yes")]);
    running
        .stand
        .lists(200, r#"{"data": [{"status": {"value": "loaded"}}]}"#);
    let mut pc = Pc::new(&running.stand.address())?;
    let run = pc.serves("normal", Some(20), &json!({}), "")?;
    pc.settings.push(format!("[strata]\nrun_config = {run:?}"));
    pc.has_free(1)?;
    let said = asks(&pc.server(Mode::Normal)?, hi().loading(SOON));
    assert_eq!(said, Ok("yes".into()));
    assert_eq!(pc.told.try_iter().count(), 0);
    Ok(())
}

#[test]
fn a_unit_is_off_only_when_somebody_left_it_so() -> anyhow::Result<()> {
    let pc = Pc::new("")?;
    let is_off = |said: &str| -> anyhow::Result<bool> {
        pc.systemctl(&format!("printf '{}'", said.replace(' ', "\\n")))?;
        Ok(Systemd { place: &pc.place }.turned_off(STRATA))
    };
    let off = "LoadState=loaded ActiveState=inactive";
    assert!(is_off(off)?);
    assert!(is_off(&format!(
        "{off} ConditionResult=no ConditionTimestampMonotonic=0"
    ))?);
    assert!(is_off(&format!(
        "{off} ConditionResult=yes ConditionTimestampMonotonic=5"
    ))?);
    // Its own check of the memory kept it from starting.
    assert!(!is_off(&format!(
        "{off} ConditionResult=no ConditionTimestampMonotonic=5"
    ))?);
    for other in ["active", "activating", "failed"] {
        assert!(!is_off(&format!("LoadState=loaded ActiveState={other}"))?);
    }
    // Somebody stopped it, and it took so long that systemd ended it.
    let forced = "LoadState=loaded ActiveState=failed Result=timeout";
    assert!(is_off(forced)?);
    assert!(!is_off("LoadState=not-found ActiveState=inactive")?);
    assert!(!is_off("")?);
    pc.systemctl("printf 'LoadState=loaded\\nActiveState=inactive\\n'; exit 1")?;
    assert!(!Systemd { place: &pc.place }.turned_off(STRATA));
    Ok(())
}

#[test]
fn a_call_is_stopped_at_any_moment() -> anyhow::Result<()> {
    let begun = "data: {\"choices\":[{\"delta\":{\"content\":\"Grey\"}}]}\n";
    for does in [String::new(), begun.to_owned()] {
        let running = stand([Does::Hangs(does.clone())]);
        let server = Pc::new(&running.stand.address())?.server(Mode::Normal)?;
        let stop = Stop::default();
        let own = stop.clone();
        let mut heard = 0;
        let (said, took) = thread::scope(|scope| {
            let stands = running.stand.clone();
            let stops = scope.spawn(move || {
                while stands.asked().is_empty() {
                    thread::yield_now();
                }
                thread::sleep(Duration::from_millis(50));
                own.now();
                Instant::now()
            });
            let said = server.ask(hi(), &mut |_| heard += 1, &stop);
            (said, stops.join().unwrap().elapsed())
        });
        assert_eq!(said, Err(Fault::stopped()));
        assert_eq!(heard, usize::from(!does.is_empty()));
        assert!(took < SOON, "{took:?}");
        // The server is not left at work on it.
        let since = Instant::now();
        while running.stand.left() == 0 {
            assert!(since.elapsed() < SOON);
            thread::yield_now();
        }
        // One that was stopped before it began asks nothing.
        assert_eq!(server.ask(hi(), &mut |_| (), &stop), Err(Fault::stopped()));
        assert_eq!(running.stand.asked().len(), 1);
    }
    Ok(())
}

#[test]
fn a_stop_waits_for_no_look_at_why_the_server_is_down() -> anyhow::Result<()> {
    let pc = Pc::new(&nowhere()?)?;
    pc.systemctl(": > \"$0.asked\"; exec /bin/sleep 30")?;
    let server = pc.server(Mode::Normal)?;
    let (stop, asked) = (Stop::default(), pc.file("bin/systemctl.asked"));
    let took = thread::scope(|scope| {
        let stops = scope.spawn(|| {
            while !asked.exists() {
                thread::yield_now();
            }
            stop.now();
            Instant::now()
        });
        assert_eq!(server.ask(hi(), &mut |_| (), &stop), Err(Fault::stopped()));
        stops.join().unwrap().elapsed()
    });
    assert!(took < SOON, "{took:?}");
    Ok(())
}

#[test]
fn a_model_that_loads_first_gets_that_much_longer() -> anyhow::Result<()> {
    let running = stand([Does::Hangs(String::new()), Does::Hangs(String::new())]);
    let mut pc = Pc::new("")?;
    let address = running.stand.address();
    pc.settings = vec![format!(
        "[model]\nbase_url = \"{address}\"\nrequest_timeout_s = 0.2"
    )];
    let server = pc.server(Mode::Normal)?;
    let mut took = Vec::new();
    for asked in [hi(), hi().loading(Duration::from_millis(600))] {
        let began = Instant::now();
        let fault = asks(&server, asked).unwrap_err();
        assert_eq!(fault.kind, Kind::Lost);
        assert_eq!(fault.text, "model server took too long to answer");
        took.push(began.elapsed());
    }
    assert!(took[0] >= Duration::from_millis(200), "{took:?}");
    assert!(took[1] >= Duration::from_millis(800), "{took:?}");
    Ok(())
}

#[test]
fn an_answer_nobody_hears_comes_as_a_whole() -> anyhow::Result<()> {
    let said = json!({"choices": [{"message": {"content": "Hi"}, "finish_reason": "stop"}]});
    let running = stand([Does::Says(200, said.to_string())]);
    let server = Pc::new(&running.stand.address())?.server(Mode::Normal)?;
    let mut heard = 0;
    let said = server.ask(hi().unheard(), &mut |_| heard += 1, &Stop::default());
    assert_eq!(said.unwrap()["content"], "Hi");
    assert_eq!(heard, 0);
    assert_eq!(running.stand.asked()[0].get("stream"), None);
    Ok(())
}

#[test]
fn the_pieces_of_an_answer_make_it_up() -> anyhow::Result<()> {
    let deltas = [
        json!({"reasoning_content": "Hm \u{1f600}"}),
        json!({"content": "Grey "}),
        json!({"content": "h\u{e9}rons\u{2028}"}),
        json!({"tool_calls": [{"index": 1, "id": "a", "function": {"name": "look", "arguments": ""}}]}),
        json!({"tool_calls": [{"index": 1, "function": {"arguments": "{}"}}]}),
    ];
    let mut said: Vec<_> = deltas
        .iter()
        .map(|delta| json!({"choices": [{"delta": delta}]}))
        .collect();
    said.push(json!({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}));
    // The lines end as the standard allows.
    let said: Vec<_> = said
        .iter()
        .zip(["\n", "\r", "\r\n"].iter().cycle())
        .collect();
    let said = said
        .iter()
        .map(|(event, end)| format!("data: {event}{end}{end}"));
    let running = stand([Does::Says(200, said.collect())]);
    let server = Pc::new(&running.stand.address())?.server(Mode::Normal)?;
    let (mut heard, mut words) = (Vec::new(), String::new());
    let mut hear = |piece: Piece<'_>| {
        if let Part::Words(more) = piece.part {
            words.push_str(more);
        }
        heard.push(piece.delta());
    };
    let answer = server.ask(hi(), &mut hear, &Stop::default()).unwrap();
    assert_eq!(answer["content"], words);
    let mut wanted = deltas.to_vec();
    wanted[0] = json!({"reasoning_content": "    "}); // nobody is shown it
    wanted[3]["tool_calls"][0]
        .as_object_mut()
        .unwrap()
        .remove("id");
    assert_eq!(heard, wanted);
    assert_eq!(answer["reasoning_content"], "Hm \u{1f600}");
    Ok(())
}

#[test]
fn each_mode_asks_with_its_own_settings_also_when_the_other_is_at_work() -> anyhow::Result<()> {
    let running = stand([Does::Hangs(String::new()), whole("coded")]);
    let address = running.stand.address();
    let mut pc = Pc::new("")?;
    let own = "{% if reasoning_effort not in ['low', 'high', 'xhigh'] %}";
    let normal = pc.serves("normal", Some(1), &json!({"Sure": 5}), "")?;
    let coding = pc.serves("coding", Some(1), &json!({"Sure": 7}), own)?;
    pc.settings = vec![format!(
        "[model]\nbase_url = \"{address}\"\nmodel = \"served\"\n\
         [strata]\nrun_config = {normal:?}\ncoding_run_config = {coding:?}\n\
         [coding]\ntemperature = 0.3\nrequest_timeout_s = 300"
    )];
    let (normal, coding) = (pc.server(Mode::Normal)?, pc.server(Mode::Coding)?);
    let thinks = || {
        question(json!({
            "messages": [], "stream": true, "max_tokens": 100,
            "reasoning_effort": "medium", "reasoning_budget_tokens": 50,
        }))
    };
    let stop = Stop::default();
    thread::scope(|scope| {
        let first = scope.spawn(|| normal.ask(hi(), &mut |_| (), &stop));
        while running.stand.asked().is_empty() {
            thread::yield_now();
        }
        assert_eq!(asks(&coding, thinks()), Ok("coded".into()));
        assert!(!first.is_finished());
        stop.now();
        assert_eq!(first.join().unwrap(), Err(Fault::stopped()));
    });
    let asked = running.stand.asked();
    let of = |at: usize| {
        json!([
            asked[at]["model"],
            asked[at]["temperature"],
            asked[at]["reasoning_effort"],
            asked[at]["logit_bias"],
        ])
    };
    assert_eq!(of(0), json!(["served", 0.7, "none", {"5": -10.0}]));
    assert_eq!(of(1), json!(["served", 0.3, "high", {"7": -10.0}]));
    Ok(())
}

#[test]
fn a_model_that_is_missing_is_the_one_of_the_mode() -> anyhow::Result<()> {
    let mut pc = Pc::new("")?;
    let normal = pc.serves("normal", Some(1), &json!({}), "")?;
    let coding = pc.serves("coding", None, &json!({}), "")?;
    pc.settings = vec![format!(
        "[model]\nbase_url = \"{}\"\n\
         [strata]\nrun_config = {normal:?}\ncoding_run_config = {coding:?}",
        nowhere()?
    )];
    let fault = asks(&pc.server(Mode::Coding)?, hi()).unwrap_err();
    assert_eq!(fault.kind, Kind::Missing);
    assert!(fault.text.contains("coding/model.gguf"), "{fault:?}");
    let fault = asks(&pc.server(Mode::Normal)?, hi()).unwrap_err();
    assert_ne!(fault.kind, Kind::Missing, "{fault:?}");
    Ok(())
}

#[test]
fn what_never_ends_is_given_up_before_it_fills_the_memory() -> anyhow::Result<()> {
    let filler = "x".repeat(1 << 16);
    let piece = json!({"choices": [{"delta": {"content": filler}}]});
    let calls: Vec<_> = (0..500)
        .map(|index| json!({"index": index, "id": filler}))
        .collect();
    let calls = json!({"choices": [{"delta": {"tool_calls": calls[..20]}}]});
    let stream = [
        filler.clone(),
        format!("data: {piece}\n"),
        format!("data: {calls}\n"),
    ];
    for (words, is_heard) in stream
        .into_iter()
        .map(|words| (words, true))
        .chain([(filler, false)])
    {
        let running = stand([Does::Floods(200, words)]);
        let server = Pc::new(&running.stand.address())?.server(Mode::Normal)?;
        let asked = if is_heard { hi() } else { hi().unheard() };
        let fault = asks(&server, asked).unwrap_err();
        assert_eq!(
            fault.text,
            "model server sent an unexpected answer: too large"
        );
    }
    // Of a refusal only its beginning is read.
    let running = stand([Does::Floods(500, "no ".to_owned())]);
    let server = Pc::new(&running.stand.address())?.server(Mode::Normal)?;
    let fault = asks(&server, hi()).unwrap_err();
    assert_eq!(
        fault.text.chars().count(),
        "model server answered 500: ".len() + 200
    );
    Ok(())
}

#[test]
fn a_letter_that_was_cut_costs_no_answer() -> anyhow::Result<()> {
    let running = stand([]);
    drop(running);
    let door = std::net::TcpListener::bind("127.0.0.1:0")?;
    let address = format!("http://{}/v1", door.local_addr()?);
    let serves = thread::spawn(move || -> std::io::Result<()> {
        use std::io::{Read as _, Write as _};
        let (mut stream, _) = door.accept()?;
        let mut asked = Vec::new();
        while !asked.ends_with(b"}") {
            let mut some = [0; 4096];
            let read = stream.read(&mut some)?;
            asked.extend_from_slice(&some[..read]);
        }
        stream.write_all(b"HTTP/1.1 200 OK\r\n\r\ndata: {\"choices\":[{\"delta\":{\"content\":\"a\xe2\x98 b\"},\"finish_reason\":\"stop\"}]}\n\n")
    });
    let said = asks(&Pc::new(&address)?.server(Mode::Normal)?, hi());
    serves.join().unwrap()?;
    assert_eq!(said, Ok("a\u{fffd} b".into()));
    Ok(())
}

#[test]
fn a_far_server_that_is_not_on_a_private_network_is_never_asked() -> anyhow::Result<()> {
    let mut pc = Pc::new("")?;
    pc.settings = far("http://127.0.0.1:9");
    let server = pc.server_at(Mode::Normal, Some(&format!("http://{NOBODYS}:9")))?;
    let began = Instant::now();
    let fault = asks(&server, hi()).unwrap_err();
    let kept = "remote model server host resolves outside your own machine or private network";
    assert_eq!(fault.text, kept);
    assert!(fault.is_remote);
    // It was neither reached for nor asked again after a pause.
    assert!(began.elapsed() < Duration::from_millis(400));

    pc.settings = far("https://127.0.0.1:9");
    pc.settings[0].push_str("\ntls_ca = \"/nonexistent/own.pem\"");
    let door = std::net::TcpListener::bind("127.0.0.1:0")?;
    let address = format!("https://{}", door.local_addr()?);
    let server = pc.server_at(Mode::Normal, Some(&address))?;
    let fault = asks(&server, hi()).unwrap_err();
    assert_eq!(fault.text, "remote model server TLS CA could not be read");
    Ok(())
}

#[test]
fn a_far_server_that_just_was_down_is_not_waited_for_again() -> anyhow::Result<()> {
    let running = stand([
        Does::Drops(String::new()),
        Does::Drops(String::new()),
        whole("yes"),
    ]);
    let address = running.stand.address();
    let mut pc = Pc::new("")?;
    pc.settings = far(&address);
    let server = pc.server(Mode::Normal)?;
    assert!(server.is_remote());
    running.stand.lists(500, "");
    assert_eq!(server.seen(), Seen::default());
    let fault = asks(&server, hi()).unwrap_err();
    assert_eq!(fault.text, "remote model server unreachable or timed out");
    assert_eq!(running.stand.asked().len(), 1);
    // Another one, that nobody looked at, is asked twice.
    assert_eq!(asks(&pc.server(Mode::Normal)?, hi()), Ok("yes".into()));
    assert_eq!(running.stand.asked().len(), 3);
    // What it says once holds for a while.
    running.stand.lists(200, r#"{"data": [{"id": "far"}]}"#);
    assert_eq!(server.seen(), Seen::default());
    let named = server.named("far".to_owned());
    asks(&named, hi()).unwrap_err();
    let asked = running.stand.asked();
    assert_eq!(asked.len(), 4);
    assert_eq!(asked[3]["model"], "far");
    Ok(())
}

#[test]
fn nothing_that_is_said_of_a_refusal_holds_the_key() -> anyhow::Result<()> {
    let mut told = Pc::new("")?;
    let running = stand([Does::Says(401, format!("no such key: {KEY}"))]);
    told.settings = vec![format!(
        "[model]\nbase_url = \"{}\"",
        running.stand.address()
    )];
    let fault = asks(&told.server(Mode::Normal)?, hi()).unwrap_err();
    assert_eq!(fault.kind, Kind::Refused);
    assert_eq!(fault.text, "model server answered 401: no such key: [key]");
    Ok(())
}

#[test]
fn the_server_is_asked_where_the_settings_have_it() -> anyhow::Result<()> {
    let mut pc = Pc::new("")?;
    for (settings, wanted) in [
        ("[strata]\nport = 9001", "http://127.0.0.1:9001/v1"),
        (
            "[model]\nbase_url = \"http://localhost:9002/own\"",
            "http://localhost:9002/own",
        ),
        (&far("http://127.0.0.1:9003")[0], "http://127.0.0.1:9003/v1"),
    ] {
        pc.settings = vec![settings.to_owned()];
        let read = pc.values()?;
        assert_eq!(
            address(&read["model"], &Strata::of(&read, Mode::Normal)),
            wanted
        );
    }
    let read = Pc::new("")?.values()?;
    let strata = Strata {
        listen: "::1".to_owned(),
        port: 9001,
        ..Strata::of(&read, Mode::Normal)
    };
    assert_eq!(address(&read["model"], &strata), "http://[::1]:9001/v1");
    Ok(())
}
