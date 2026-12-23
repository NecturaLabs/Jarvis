//! Exclusive microphone ownership. Only an explicit toggle starts a capture.
//! A dictation is draft text, and a wake transcript never executes a shortcut.
use crate::{
    Args, Console, Profile, Reply,
    host::{self, Runtime},
    sessions::Session,
    storage,
};
use anyhow::{Result, ensure};
use jarvis_gateway::Gateway;
use jarvis_voice::Sound;
use serde_json::{Value, json};
use std::{
    env,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
        mpsc::Sender,
    },
    thread::{self, JoinHandle},
};

pub const DISCLOSURE: &str = "Starting wake listening. Speech bursts go to your signed-in server to detect the wake word and transcribe requests.";

struct Capture {
    stop: Arc<AtomicBool>,
    cancel: Arc<AtomicBool>,
    worker: Option<JoinHandle<()>>,
    wake: bool,
}
impl Drop for Capture {
    fn drop(&mut self) {
        self.cancel.store(true, Ordering::Release);
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
        }
    }
}
pub struct Voice {
    enabled: bool,
    relay: Sender<Value>,
    capture: Option<Capture>,
    generation: u64,
}
impl Voice {
    pub fn new(enabled: bool, relay: Sender<Value>) -> Self {
        Self {
            enabled,
            relay,
            capture: None,
            generation: 0,
        }
    }
    pub fn enabled(&self) -> bool {
        self.enabled
    }
    pub fn listening(&self) -> bool {
        self.capture.as_ref().is_some_and(|c| c.wake)
    }
    pub fn status(&self) -> Value {
        json!({"type":"status","voice":if self.listening(){"listening"}else{"off"},
            "ptt_recording":self.capture.as_ref().is_some_and(|c| !c.wake && !c.stop.load(Ordering::Acquire))})
    }
    pub fn close(&mut self) {
        self.generation = self.generation.wrapping_add(1);
        self.capture = None;
    }
    pub fn accepts(&self, event: &Value) -> bool {
        self.capture.is_some() && event["generation"] == self.generation
    }
    pub fn toggle(&mut self, rt: &Runtime, wake: bool) -> Result<()> {
        ensure!(self.enabled, "Voice is disabled (--no-voice).");
        if let Some(c) = &self.capture {
            if wake && c.wake {
                return Ok(());
            }
            if !wake && !c.wake {
                c.stop.store(true, Ordering::Release);
                return Ok(());
            }
            anyhow::bail!("Stop the current recording before switching microphone modes.");
        }
        ensure!(rt.active(), "Sign-in or project changed");
        let g = Gateway::new(rt.host.p.state.clone()).map_err(anyhow::Error::msg)?;
        ensure!(g.account() == rt.host.gateway.account(), "Sign-in changed");
        let vad = rt.host.p.vad_path();
        let mut capture = Capture {
            stop: Arc::new(AtomicBool::new(false)),
            cancel: Arc::new(AtomicBool::new(false)),
            worker: None,
            wake,
        };
        let (stop, cancel, tx) = (
            capture.stop.clone(),
            capture.cancel.clone(),
            self.relay.clone(),
        );
        let generation = self.generation;
        capture.worker = Some(thread::Builder::new().name("jarvis-voice".into()).spawn(
            move || {
                let send = |event: Value| {
                    if !cancel.load(Ordering::Acquire)
                        && tx
                            .send(json!({"type":"voice","generation":generation,"event":event}))
                            .is_err()
                    {
                        cancel.store(true, Ordering::Release);
                    }
                };
                if wake {
                    let _ = jarvis_voice::listen(
                        &g,
                        &vad,
                        Sound::Microphone,
                        None,
                        &cancel,
                        &mut |event| send(event),
                    );
                } else {
                    match jarvis_voice::dictate(&g, &stop, &cancel) {
                        Ok(words) if !words.trim().is_empty() => {
                            send(json!({"type":"dictation","text":words}))
                        }
                        Err(error) => send(json!({"type":"error","error":error})),
                        _ => {}
                    }
                }
                send(json!({"type":"stopped"}));
            },
        )?);
        self.capture = Some(capture);
        Ok(())
    }
    pub fn speak(
        &self,
        rt: &Runtime,
        spoken: bool,
        reply: &str,
        cancel: &AtomicBool,
    ) -> Result<()> {
        if self.enabled && (spoken || rt.host.p.enabled("client", "speak_replies")) && rt.active() {
            jarvis_voice::speak(&rt.host.gateway, reply, cancel).map_err(anyhow::Error::msg)?;
        }
        Ok(())
    }
}

pub fn listen(p: Profile, args: &Args, no_speak: bool, cancel: &AtomicBool) -> Result<Reply> {
    let folder = storage::canonical(&args.folder.clone().unwrap_or(env::current_dir()?))?;
    if !matches!(args.mode(), "yolo" | "yolofr") && !jarvis_local::is_trusted(&folder, &p.state) {
        if !storage::confirm(&format!("Trust folder {}?", folder.display())) {
            return Ok(Reply::error(
                2,
                "This project must be trusted in the terminal first.",
            ));
        }
        jarvis_local::trust(&folder, &p.state).map_err(anyhow::Error::msg)?;
    }
    let effort = args.effort.clone().unwrap_or_else(|| p.effort().into());
    let conv = Session::new(&folder, &effort);
    let mut rt = match host::open(p, folder, "listen", args.mode(), &effort, conv) {
        Ok(v) => v,
        Err(e) => return Ok(Reply::error(2, format!("jarvis: {e}"))),
    };
    let g = Gateway::new(rt.host.p.state.clone()).map_err(anyhow::Error::msg)?;
    ensure!(g.account() == rt.host.gateway.account(), "Sign-in changed");
    println!("{DISCLOSURE}\nPress Ctrl+C to stop listening.");
    let vad = rt.host.p.vad_path();
    // The microphone must keep consuming PCM while the response or speech is in flight.
    // A slow response must not grow an unbounded queue of stale voice requests.
    let result = thread::scope(|scope| {
        let (tx, rx) = std::sync::mpsc::sync_channel(8);
        let receiver = scope.spawn(move || {
            jarvis_voice::listen(&g, &vad, Sound::Microphone, None, cancel, &mut |event| {
                if tx.try_send(event).is_err() {
                    cancel.store(true, Ordering::Release);
                }
            })
        });
        for event in rx {
            if cancel.load(Ordering::Acquire) || !rt.active() {
                cancel.store(true, Ordering::Release);
                break;
            }
            let reply = listener_event(&event, no_speak, |words| {
                rt.turn(words, cancel, &mut Console { agent: false })
            });
            match reply {
                Ok(Some(text)) => {
                    if let Err(err) = jarvis_voice::speak(&rt.host.gateway, &text, cancel) {
                        eprintln!("jarvis: {}", storage::redacted(&err));
                    }
                }
                Ok(None) => {}
                Err(err) => eprintln!("jarvis: {}", storage::redacted(&err.to_string())),
            }
        }
        receiver
            .join()
            .unwrap_or_else(|_| Err("Voice listener stopped.".into()))
    });
    Ok(match result {
        Ok(()) => Reply::message(0, ""),
        Err(e) => Reply::error(1, storage::redacted(&e)),
    })
}

fn listener_event(
    event: &Value,
    no_speak: bool,
    turn: impl FnOnce(&str) -> Result<String>,
) -> Result<Option<String>> {
    // The worker returns fatal errors after joining. A failed individual
    // transcription can leave the listener running for the next wake.
    if event["type"] == "error" && event["fatal"] != true {
        anyhow::bail!(
            "{}",
            event["error"].as_str().unwrap_or("Transcription failed.")
        );
    }
    if event["type"] == "wake" {
        println!(
            "[wake: {}] Listening…",
            storage::redacted(event["phrase"].as_str().unwrap_or_default())
        );
    } else if event["type"] == "final"
        && let Some(words) = event["text"].as_str().filter(|s| !s.trim().is_empty())
    {
        println!("\nYou: {}", storage::redacted(words));
        let reply = turn(words)?;
        println!("Jarvis: {}", storage::redacted(&reply));
        if !no_speak {
            return Ok(Some(reply));
        }
    }
    Ok(None)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn listener_reports_recoverable_errors_and_only_speaks_final_turns() -> Result<()> {
        let never = |_: &str| -> Result<String> { panic!("unexpected turn") };
        let error = json!({"type":"error","error":"service unavailable"});
        assert!(listener_event(&error, false, never).is_err());
        for event in [
            json!({"type":"wake","phrase":"hello"}),
            json!({"type":"final","text":"   "}),
            json!({"type":"cancelled"}),
            json!({"type":"error","error":"input unavailable","fatal":true}),
        ] {
            assert!(listener_event(&event, false, never)?.is_none());
        }
        let event = json!({"type":"final","text":"question"});
        for no_speak in [true, false] {
            let mut answered = false;
            let speech = listener_event(&event, no_speak, |words| {
                assert_eq!(words, "question");
                answered = true;
                Ok("reply".into())
            })?;
            assert!(answered);
            assert_eq!(speech.as_deref(), (!no_speak).then_some("reply"));
        }
        Ok(())
    }
}
