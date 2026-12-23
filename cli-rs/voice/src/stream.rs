//! The gateway owns authentication, timeouts and WebSocket framing. The same
//! authenticated wake socket stays open across bursts and dictation turns.
use crate::{
    Frame, RATE, SAMPLES, Sound,
    audio::Frames,
    followup::{Direct, Said},
    set,
    vad::{Burst, Detector, Gate},
};
use jarvis_contracts::{Json, LIMITS};
use jarvis_gateway::VoiceSocket;
use serde_json::{Value, json};
use std::{
    sync::{atomic::AtomicBool, mpsc::TryRecvError},
    time::{Duration, Instant},
};

const AUDIO: Json = LIMITS.at("audio");
const POLL: Duration = Duration::from_millis(20);
const MIC_TIMEOUT: Duration = Duration::from_secs(5);
pub(crate) const FINAL_TIMEOUT: Duration =
    Duration::from_secs(AUDIO.at("words_wait_s").whole() as u64);
const WAKE: Json = LIMITS.at("wake_listen");
const PING: Duration = Duration::from_secs(WAKE.at("ping_s").whole() as u64);
// A wake word is heard within this of the speech it was in.
const AFTER_BURST: Duration = Duration::from_secs(WAKE.at("after_burst_s").whole() as u64);
pub(crate) const MAX_TURN: Duration = Duration::from_secs(AUDIO.at("recording_s").whole() as u64);
// The host discards what is longer. Split on a common boundary
// between 512-sample input windows and the detector's 1280-sample frames.
const BURST_FRAMES: usize = (WAKE.at("burst_s").whole() * RATE / SAMPLES) / 5 * 5;
const MIC_ERROR: &str = "Microphone stopped. Check the input device and microphone permission.";

const APP_ERROR: &str = "The app's sound can no longer be heard. Check that PipeWire runs.";

pub(crate) enum Packet<'a> {
    Control(&'static str),
    Audio(&'a Frame),
}

pub(crate) trait Socket {
    fn send(&mut self, packet: Packet<'_>, cancel: &AtomicBool) -> Result<(), String>;
    fn poll(&mut self, cancel: &AtomicBool) -> Result<Option<Value>, String>;
}

impl Socket for VoiceSocket {
    fn send(&mut self, packet: Packet<'_>, cancel: &AtomicBool) -> Result<(), String> {
        match packet {
            Packet::Control(kind) => self.send_json(&json!({"type":kind}), cancel),
            Packet::Audio(frame) => self.send_bytes(frame, cancel),
        }
    }

    fn poll(&mut self, cancel: &AtomicBool) -> Result<Option<Value>, String> {
        self.receive(POLL, cancel)
    }
}

pub(crate) fn field(event: &Value, name: &str) -> String {
    event[name]
        .as_str()
        .unwrap_or_default()
        .chars()
        .map(|c| {
            if c.is_control() || matches!(c, '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}') {
                ' '
            } else {
                c
            }
        })
        .collect::<String>()
        .trim()
        .to_owned()
}

pub(crate) fn error(event: &Value) -> String {
    let message = field(event, "error");
    if message.is_empty() {
        "Voice request failed.".into()
    } else {
        message.chars().take(1024).collect()
    }
}

pub(crate) fn dictate(
    socket: &mut impl Socket,
    frames: &Frames,
    stop: &AtomicBool,
    cancel: &AtomicBool,
) -> Result<String, String> {
    let started = Instant::now();
    let mut last_audio = None;
    let mut stopped: Option<Instant> = None;
    while !set(cancel) {
        if let Some(end) = stopped {
            if end.elapsed() >= FINAL_TIMEOUT {
                return Err("Timed out waiting for the final transcript.".into());
            }
        } else {
            if started.elapsed() > MAX_TURN + FINAL_TIMEOUT {
                return Err("Dictation exceeded the recording limit.".into());
            }
            // Drain early audio in bounded batches so server messages still
            // make progress. End only after the recording worker closes.
            for _ in 0..8 {
                match frames.try_recv() {
                    Ok(frame) => {
                        socket.send(Packet::Audio(&frame), cancel)?;
                        last_audio = Some(Instant::now());
                    }
                    Err(TryRecvError::Disconnected)
                        if set(stop) && !set(cancel) && last_audio.is_some() =>
                    {
                        socket.send(Packet::Control("stop"), cancel)?;
                        stopped = Some(Instant::now());
                        break;
                    }
                    Err(TryRecvError::Empty)
                        if last_audio.unwrap_or(started).elapsed() < MIC_TIMEOUT =>
                    {
                        break;
                    }
                    Err(_) => return Err(MIC_ERROR.into()),
                }
            }
        }
        if let Some(event) = socket.poll(cancel)? {
            match event["type"].as_str() {
                Some("final") if last_audio.is_some() => return Ok(field(&event, "text")),
                Some("final") => return Err(MIC_ERROR.into()),
                Some("error") => return Err(error(&event)),
                _ => {}
            }
        }
    }
    Ok(String::new())
}

pub(crate) struct Wake<D> {
    detector: D,
    gate: Gate,
    sent: usize,
    last_burst: Option<Instant>,
    turn: Option<Instant>,
    /// How long nothing may come. A microphone always sends. An app may play nothing for hours.
    quiet: Option<Duration>,
    lost: &'static str,
}

impl<D: Detector> Wake<D> {
    pub(crate) fn new(detector: D, gate: Gate, sound: Sound<'_>) -> Self {
        let (quiet, lost) = match sound {
            Sound::Microphone => (Some(MIC_TIMEOUT), MIC_ERROR),
            Sound::Apps(_) => (None, APP_ERROR),
        };
        Self {
            quiet,
            lost,
            detector,
            gate,
            sent: 0,
            last_burst: None,
            turn: None,
        }
    }

    /// With `direct`, a request may also come without the wake word for a while.
    pub(crate) fn listen<S: Socket>(
        &mut self,
        socket: &mut S,
        frames: &Frames,
        mut direct: Option<Direct<'_, S>>,
        cancel: &AtomicBool,
        notify: &mut dyn FnMut(Value),
    ) -> Result<(), String> {
        let mut said: Option<Said<S>> = None;
        let mut last_ping = Instant::now();
        let mut last_audio = last_ping;
        while !set(cancel) {
            if let Some(event) = socket.poll(cancel)?
                && !set(cancel)
            {
                self.event(&event, notify)?;
            }
            if self.turn.is_some() {
                said = None; // The wake word was said after all.
            } else if let Some((over, began)) = said
                .as_mut()
                .and_then(|said| Some((said.poll(cancel)?, said.began)))
            {
                said = None;
                self.start_over();
                if let Some(event) = over {
                    // One answer, one request. What is still being said is not another.
                    if let Some(direct) = &direct
                        && event["type"] == "final"
                    {
                        direct.when.took(began);
                    }
                    notify(event);
                }
            }
            if set(cancel) {
                break;
            }
            if last_ping.elapsed() >= PING {
                socket.send(Packet::Control("ping"), cancel)?;
                last_ping = Instant::now();
            }
            if self.turn.is_some_and(|t| t.elapsed() >= MAX_TURN) {
                return Err("Wake dictation timed out.".into());
            }
            for _ in 0..8 {
                match frames.try_recv() {
                    Ok(frame) => {
                        last_audio = Instant::now();
                        if let Some(said) = &mut said {
                            said.hear(&frame, cancel);
                            continue;
                        }
                        let speech = self.gated(&frame)?;
                        if let Some(Burst::Start(recent)) = &speech
                            && let Some(direct) = &mut direct
                            && direct.when.allowed()
                        {
                            let begun = (direct.connect)()
                                .and_then(|new| Said::begin(new, recent.iter().copied(), cancel));
                            match begun {
                                Ok(new) => said = Some(new),
                                Err(why) => {
                                    self.start_over();
                                    notify(json!({"type":"error", "error":why}));
                                }
                            }
                            continue;
                        }
                        self.pass(speech, &frame, socket, cancel)?;
                    }
                    Err(TryRecvError::Empty)
                        if self.quiet.is_none_or(|limit| last_audio.elapsed() < limit) =>
                    {
                        break;
                    }
                    Err(_) => return Err(self.lost.into()),
                }
            }
        }
        Ok(())
    }

    fn event(&mut self, event: &Value, notify: &mut dyn FnMut(Value)) -> Result<(), String> {
        match event["type"].as_str() {
            Some("wake") => {
                // A match must follow audio we actually sent. Never switch to
                // ungated capture on an unsolicited or repeated wake event.
                if self.turn.is_some()
                    || !self.last_burst.is_some_and(|t| t.elapsed() < AFTER_BURST)
                {
                    return Err("Unexpected wake event from the gateway.".into());
                }
                self.turn = Some(Instant::now());
                self.gate.reset();
                let phrase = field(event, "phrase");
                let phrase = if phrase.is_empty() {
                    "hey jarvis"
                } else {
                    &phrase
                };
                notify(json!({"type":"wake", "phrase":phrase}));
            }
            Some(kind @ ("final" | "cancelled" | "error")) => {
                let heard = self.turn.take().is_some();
                self.start_over();
                if kind == "error" {
                    notify(json!({"type":"error", "error":error(event)}));
                } else if kind == "final" && heard {
                    let text = field(event, "text");
                    if !text.is_empty() {
                        notify(json!({"type":"final", "text":text}));
                    }
                }
            }
            _ => {}
        }
        Ok(())
    }

    fn start_over(&mut self) {
        self.last_burst = None;
        self.sent = 0;
        self.detector.reset();
        self.gate.reset();
    }

    /// What this frame is to a burst of speech. Nothing while a request is said after the wake
    /// word, when everything is sent.
    fn gated(&mut self, frame: &Frame) -> Result<Option<Burst>, String> {
        if self.turn.is_some() {
            return Ok(None);
        }
        let score = self.detector.score(frame)?;
        self.gate.feed(frame, score).map(Some)
    }

    fn pass(
        &mut self,
        speech: Option<Burst>,
        frame: &Frame,
        socket: &mut impl Socket,
        cancel: &AtomicBool,
    ) -> Result<(), String> {
        let Some(speech) = speech else {
            return socket.send(Packet::Audio(frame), cancel);
        };
        match speech {
            Burst::Silence => return Ok(()),
            Burst::Start(recent) => {
                socket.send(Packet::Control("burst_start"), cancel)?;
                self.sent = recent.len();
                for chunk in recent {
                    socket.send(Packet::Audio(&chunk), cancel)?;
                }
            }
            kind @ (Burst::Continue | Burst::End) => {
                if self.sent == BURST_FRAMES {
                    socket.send(Packet::Control("burst_end"), cancel)?;
                    socket.send(Packet::Control("burst_start"), cancel)?;
                    self.sent = 0;
                }
                socket.send(Packet::Audio(frame), cancel)?;
                self.sent += 1;
                if matches!(kind, Burst::End) {
                    socket.send(Packet::Control("burst_end"), cancel)?;
                    self.sent = 0;
                }
            }
        }
        self.last_burst = Some(Instant::now());
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        collections::VecDeque,
        sync::{atomic::Ordering, mpsc},
    };

    #[derive(Default)]
    struct Script {
        replies: VecDeque<Value>,
        frames: Vec<u8>,
        commands: Vec<(&'static str, usize)>,
    }

    impl Socket for Script {
        fn send(&mut self, packet: Packet<'_>, cancel: &AtomicBool) -> Result<(), String> {
            assert!(!set(cancel));
            match packet {
                Packet::Audio(frame) => {
                    assert!(frame.iter().all(|v| *v == frame[0]));
                    self.frames.push(frame[0]);
                }
                Packet::Control(name) => self.commands.push((name, self.frames.len())),
            }
            Ok(())
        }

        fn poll(&mut self, cancel: &AtomicBool) -> Result<Option<Value>, String> {
            let reply = self.replies.pop_front().ok_or("disconnected")?;
            if reply == "cancel" {
                cancel.store(true, Ordering::Release);
                return Ok(None);
            }
            Ok(Some(reply))
        }
    }

    #[derive(Default)]
    struct Scores {
        resets: usize,
        scored: usize,
    }

    impl Detector for Scores {
        fn score(&mut self, frame: &Frame) -> Result<f32, String> {
            self.scored += 1;
            Ok(if frame[0] >= 100 { 1. } else { 0. })
        }
        fn reset(&mut self) {
            self.resets += 1;
        }
    }

    fn wake() -> Wake<Scores> {
        let gate = Gate::new(&json!({"pre_roll_s":0.064, "hangover_s":0.064})).unwrap();
        Wake::new(Scores::default(), gate, Sound::Microphone)
    }

    fn frame(
        wake: &mut Wake<Scores>,
        frame: &Frame,
        socket: &mut Script,
        cancel: &AtomicBool,
    ) -> Result<(), String> {
        let speech = wake.gated(frame)?;
        wake.pass(speech, frame, socket, cancel)
    }

    #[test]
    fn failed_capture_cannot_commit_a_turn_when_release_races_disconnect() {
        let (tx, rx) = mpsc::channel();
        drop(tx);
        let mut socket = Script::default();
        socket
            .replies
            .push_back(json!({"type":"final", "text":"unexpected"}));
        let result = dictate(
            &mut socket,
            &rx,
            &AtomicBool::new(true),
            &AtomicBool::new(false),
        );
        assert!(result.is_err());
        assert!(socket.commands.is_empty());
    }

    #[test]
    fn dictation_flushes_once_then_returns_only_final_words() {
        let (tx, rx) = mpsc::channel();
        for i in 0..12 {
            tx.send([i; 1024]).unwrap();
        }
        drop(tx);
        let mut socket = Script::default();
        socket.replies.extend([
            json!({"type":"ready"}),
            json!({"type":"words","text":"partial"}),
            json!({"type":"final","text":"  confirmed words  ","clip":"private"}),
        ]);
        let words = dictate(
            &mut socket,
            &rx,
            &AtomicBool::new(true),
            &AtomicBool::new(false),
        )
        .unwrap();
        assert_eq!(words, "confirmed words");
        assert_eq!(socket.frames, (0..12).collect::<Vec<_>>());
        assert_eq!(socket.commands, [("stop", 12)]);
    }

    #[test]
    fn cancelled_dictation_abandons_the_socket_without_sending_stop() {
        let (tx, rx) = mpsc::channel();
        tx.send([42; 1024]).unwrap();
        let mut socket = Script::default();
        socket
            .replies
            .extend([json!("cancel"), json!({"type":"final","text":"stale"})]);
        let cancel = AtomicBool::new(false);
        let result = dictate(&mut socket, &rx, &AtomicBool::new(false), &cancel);
        assert_eq!(result.unwrap(), "");
        assert_eq!(socket.frames, [42]);
        assert!(socket.commands.is_empty());
        assert!(set(&cancel));
    }

    #[test]
    fn dictation_reports_disconnection_device_failure_and_safe_gateway_errors() {
        let (tx, rx) = mpsc::channel();
        let flag = AtomicBool::new(false);
        let mut socket = Script::default();
        socket
            .replies
            .push_back(json!({"type":"error","error":"busy\u{1b}"}));
        assert_eq!(dictate(&mut socket, &rx, &flag, &flag).unwrap_err(), "busy");
        assert_eq!(
            dictate(&mut socket, &rx, &flag, &flag).unwrap_err(),
            "disconnected"
        );
        drop(tx);
        assert_eq!(
            dictate(&mut socket, &rx, &flag, &flag).unwrap_err(),
            MIC_ERROR
        );
    }

    #[test]
    fn wake_stream_keeps_silence_local_and_returns_to_filtering_after_each_turn() {
        let mut wake = wake();
        let mut socket = Script::default();
        let cancel = AtomicBool::new(false);
        let mut events = vec![];
        for i in [1, 2, 3, 100, 4, 5, 6, 7] {
            frame(&mut wake, &[i; 1024], &mut socket, &cancel).unwrap();
        }
        assert_eq!(socket.commands, [("burst_start", 0), ("burst_end", 4)]);
        assert_eq!(socket.frames, [3, 100, 4, 5]);
        for event in [
            json!({"type":"cancelled"}),
            json!({"type":"error","error":"busy"}),
            json!({"type":"final","text":"   "}),
            json!({"type":"final","text":"  result  ","clip":"ignored"}),
        ] {
            frame(&mut wake, &[101; 1024], &mut socket, &cancel).unwrap();
            wake.event(&json!({"type":"wake","phrase":"hello"}), &mut |e| {
                events.push(e)
            })
            .unwrap();
            let calls = wake.detector.scored;
            frame(&mut wake, &[9; 1024], &mut socket, &cancel).unwrap();
            assert_eq!(wake.detector.scored, calls);
            assert_eq!(socket.frames.last(), Some(&9));
            wake.event(&event, &mut |e| events.push(e)).unwrap();
            frame(&mut wake, &[10; 1024], &mut socket, &cancel).unwrap();
            assert_eq!(wake.detector.scored, calls + 1);
            assert_eq!(socket.frames.last(), Some(&9));
        }
        let heard = json!({"type":"wake","phrase":"hello"});
        assert_eq!(
            events,
            [
                heard.clone(),
                heard.clone(),
                json!({"type":"error","error":"busy"}),
                heard.clone(),
                heard,
                json!({"type":"final","text":"result"})
            ]
        );
        assert_eq!(wake.detector.resets, 4);
    }

    #[test]
    fn long_bursts_split_on_server_frame_boundaries_without_losing_audio() {
        let mut wake = wake();
        let mut socket = Script::default();
        let flag = AtomicBool::new(false);
        let cases: Value =
            serde_json::from_str(include_str!("../../../contracts/cases/speech_burst.json"))
                .unwrap();
        let long = &cases["long"];
        let chunks = long["chunks"].as_u64().unwrap() as usize;
        for _ in 0..chunks {
            frame(&mut wake, &[120; 1024], &mut socket, &flag).unwrap();
        }
        assert_eq!(socket.frames, vec![120; chunks]);
        assert_eq!(json!(socket.commands), long["sent"]);
        assert_eq!(wake.detector.resets, 0);
    }

    #[test]
    fn the_shared_messages_are_the_ones_sent_and_understood() {
        let shared: Value =
            serde_json::from_str(include_str!("../../../contracts/messages.json")).unwrap();
        let message = |channel: &str, kind: &str| {
            let mut fields = shared[channel][kind]["required"].clone();
            fields["type"] = json!(kind);
            fields
        };
        let flag = AtomicBool::new(false);
        let mut socket = Script::default();
        let mut events = vec![];
        let mut wake = wake();
        for i in [100, 1, 2, 3] {
            frame(&mut wake, &[i; 1024], &mut socket, &flag).unwrap();
        }
        for kind in [
            "ready",
            "alive",
            "pong",
            "wake",
            "words",
            "final",
            "cancelled",
            "error",
        ] {
            wake.event(&message("wake_listen_down", kind), &mut |e| events.push(e))
                .unwrap();
        }
        let kinds: Vec<_> = events.iter().map(|e| e["type"].as_str().unwrap()).collect();
        assert_eq!(kinds, ["wake", "final", "error"]);
        assert_eq!(events[1]["text"], "Play jazz.");
        assert_eq!(shared["wake_listen_down"].as_object().unwrap().len(), 8);
        for (command, _) in socket.commands {
            assert!(shared["wake_listen_up"][command].is_object(), "{command}");
        }

        let (tx, rx) = mpsc::channel();
        tx.send([1; 1024]).unwrap();
        drop(tx);
        let mut socket = Script::default();
        socket
            .replies
            .extend(["ready", "words", "final"].map(|kind| message("listen_down", kind)));
        let words = dictate(&mut socket, &rx, &AtomicBool::new(true), &flag).unwrap();
        assert_eq!(words, "Play jazz.");
        assert_eq!(socket.commands, [("stop", 1)]);
        assert!(shared["listen_up"]["stop"].is_object());
    }

    #[test]
    fn interrupted_wake_burst_leaves_pending_audio_unsent() {
        for disconnect in [false, true] {
            let mut wake = wake();
            let mut socket = Script::default();
            let cancel = AtomicBool::new(false);
            let (tx, rx) = mpsc::channel();
            frame(&mut wake, &[120; 1024], &mut socket, &cancel).unwrap();
            tx.send([121; 1024]).unwrap();
            if !disconnect {
                socket.replies.push_back(json!("cancel"));
            }
            let result = wake.listen(&mut socket, &rx, None, &cancel, &mut |_| {
                panic!("unexpected turn")
            });
            if disconnect {
                assert_eq!(result.unwrap_err(), "disconnected");
            } else {
                result.unwrap();
                assert!(set(&cancel));
            }
            assert_eq!(socket.commands, [("burst_start", 0)]);
            assert_eq!(socket.frames, [120]);
            assert_eq!(rx.try_recv().unwrap(), [121; 1024]);
        }
    }

    #[test]
    fn wake_callback_cancellation_stops_before_the_next_upload() {
        let mut wake = wake();
        let mut socket = Script::default();
        let (tx, rx) = mpsc::channel();
        tx.send([120; 1024]).unwrap();
        socket.replies.extend([
            json!({"type":"ready"}),
            json!({"type":"wake","phrase":"hello"}),
        ]);
        let cancel = AtomicBool::new(false);
        wake.listen(&mut socket, &rx, None, &cancel, &mut |event| {
            assert_eq!(event, json!({"type":"wake","phrase":"hello"}));
            tx.send([121; 1024]).unwrap();
            cancel.store(true, Ordering::Release);
        })
        .unwrap();
        assert_eq!(socket.frames, [120]);
        assert!(set(&cancel));
    }

    #[test]
    fn an_app_may_pause_and_a_microphone_may_not() {
        let gate = || Gate::new(&json!({"pre_roll_s":0.064, "hangover_s":0.064})).unwrap();
        let listen = |sound, frames: &Frames, quiet: Option<Duration>| {
            let mut wake = Wake::new(Scores::default(), gate(), sound);
            wake.quiet = wake.quiet.and(quiet);
            let mut socket = Script::default();
            socket
                .replies
                .extend([json!({"type":"ready"}), json!("cancel")]);
            let cancel = AtomicBool::new(false);
            wake.listen(&mut socket, frames, None, &cancel, &mut |_| {})
        };
        let apps = ["call".to_owned()];
        let (tx, rx) = mpsc::channel();
        assert_eq!(
            listen(Sound::Apps(&apps), &rx, Some(Duration::ZERO)),
            Ok(())
        );
        let quiet = listen(Sound::Microphone, &rx, Some(Duration::ZERO));
        assert_eq!(quiet, Err(MIC_ERROR.to_owned()));
        drop(tx);
        let lost = listen(Sound::Apps(&apps), &rx, None);
        assert_eq!(lost, Err(APP_ERROR.to_owned()));
    }

    #[test]
    fn unsolicited_wake_cannot_start_an_ungated_upload() {
        let mut wake = wake();
        let mut socket = Script::default();
        let flag = AtomicBool::new(false);
        let (tx, rx) = mpsc::channel();
        tx.send([0; 1024]).unwrap();
        socket.replies.extend([
            json!({"type":"final","text":"unexpected"}),
            json!({"type":"wake"}),
        ]);
        assert!(
            wake.listen(&mut socket, &rx, None, &flag, &mut |_| panic!(
                "unsolicited event"
            ))
            .is_err()
        );
        assert!(socket.frames.is_empty());
        assert!(socket.commands.is_empty());
    }
}
