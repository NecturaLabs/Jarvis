//! Blocking, opt-in voice for the native client. Run each call on a worker.
//!
//! Show a microphone indicator for the duration of capture. Before enabling
//! wake listening, disclose that speech bursts go to the signed-in server.
//! Use a fresh cancellation flag per worker and leave it set until the worker
//! returns. Cancellation drops the socket and discards any pending result.
//!
//! Linux uses a raw PCM pipe to `pw-cat` or `pacat`. There it can also listen to what named
//! apps play instead of the microphone (ADR 0078). Windows and macOS use
//! the default device via WASAPI and CoreAudio. Only wake listening loads
//! Silero, which runs locally in RTen after its SHA-256 check.
#![forbid(unsafe_code)]

mod audio;
mod followup;
mod stream;
mod vad;

pub use followup::FollowUp;

use followup::Direct;
use jarvis_contracts::LIMITS;
use jarvis_gateway::Gateway;
use serde_json::{Value, json};
use std::{
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
    time::Duration,
};

const RATE: usize = LIMITS.at("audio").at("rate_hz").whole();
const SAMPLES: usize = LIMITS.at("speech_detector").at("chunk_samples").whole();
type Frame = [u8; SAMPLES * 2];

/// What is listened to.
#[derive(Clone, Copy)]
pub enum Sound<'a> {
    Microphone,
    /// What the apps with these names play, on Linux with PipeWire. Without a name, nothing is.
    Apps(&'a [String]),
}

/// The silence around an answer that a screen share carries.
const SHARED: Duration = Duration::from_millis(200);

fn set(flag: &AtomicBool) -> bool {
    flag.load(Ordering::Acquire)
}

fn unless_cancelled<T: Default>(
    cancel: &AtomicBool,
    work: impl FnOnce() -> Result<T, String>,
) -> Result<T, String> {
    if set(cancel) {
        return Ok(T::default());
    }
    let result = work();
    if set(cancel) {
        Ok(T::default())
    } else {
        result
    }
}

/// Synthesize with the account voice and play PCM WAV. A muted environment,
/// empty text or cancellation is a no-op.
pub fn speak(g: &Gateway, text: &str, cancel: &AtomicBool) -> Result<(), String> {
    say(g, text, Duration::ZERO, cancel)
}

/// Speak for listeners who hear this computer through a shared screen.
pub fn speak_shared(g: &Gateway, text: &str, cancel: &AtomicBool) -> Result<(), String> {
    say(g, text, SHARED, cancel)
}

fn say(g: &Gateway, text: &str, silence: Duration, cancel: &AtomicBool) -> Result<(), String> {
    if audio::muted() {
        return Ok(());
    }
    unless_cancelled(cancel, || {
        speech(
            text,
            cancel,
            |body| g.request_bytes("POST", "/gateway/v1/speech", body, cancel),
            |wav| audio::play(wav, silence, cancel),
        )
    })
}

fn speech(
    text: &str,
    cancel: &AtomicBool,
    mut synthesize: impl FnMut(&Value) -> Result<Vec<u8>, String>,
    mut play: impl FnMut(Vec<u8>) -> Result<(), String>,
) -> Result<(), String> {
    // The gateway accepts this many Unicode characters per request.
    const ROOM: usize = LIMITS.at("speech").at("request_characters").whole();
    let mut remaining = text.trim();
    while !remaining.is_empty() && !set(cancel) {
        let end = remaining
            .char_indices()
            .nth(ROOM)
            .map_or(remaining.len(), |(i, _)| {
                remaining[..i].rfind(char::is_whitespace).unwrap_or(i)
            });
        let (part, rest) = remaining.split_at(end);
        let wav = synthesize(&json!({"text":part.trim_end(),"format":"wav"}))?;
        if !set(cancel) {
            play(wav)?;
        }
        remaining = rest.trim_start();
    }
    Ok(())
}

/// Capture until `stop`, send the buffered tail and wait for the final words.
/// `cancel` discards the turn and returns an empty string, even during setup.
pub fn dictate(g: &Gateway, stop: &AtomicBool, cancel: &AtomicBool) -> Result<String, String> {
    unless_cancelled(cancel, || {
        if set(stop) {
            return Ok(String::new());
        }
        // Start capture before the handshake so early syllables are not lost.
        audio::capture(Sound::Microphone, stop, cancel, |frames| {
            let mut socket = g.voice_socket("/gateway/v1/listen", cancel)?;
            stream::dictate(&mut socket, frames, stop, cancel)
        })
    })
}

/// Listen to a sound until cancelled. `vad` is the full cache file path, typically
/// `vad/silero_vad.onnx`. Events are `wake` (phrase), `final` (nonempty text),
/// and `error` (error). Errors marked `fatal` are also returned to the caller.
/// Forward events promptly. The callback runs on the audio processing thread.
/// While `follow_up` allows it, a request needs no wake word. Its `final` says `follow_up`.
pub fn listen(
    g: &Gateway,
    vad: &Path,
    sound: Sound<'_>,
    follow_up: Option<&FollowUp>,
    cancel: &AtomicBool,
    notify: &mut dyn FnMut(Value),
) -> Result<(), String> {
    let result = unless_cancelled(cancel, || {
        audio::check_input()?;
        if let Sound::Apps(names) = sound
            && names.iter().all(|name| name.trim().is_empty())
        {
            return Err("No app is named, so there is nothing to listen to.".into());
        }
        let info = g.request("GET", "/gateway/v1/wake", &Value::Null, cancel)?;
        if info["available"] != true {
            return Err("Wake listening is unavailable on this server.".into());
        }
        let gate = vad::Gate::new(&info["vad"])?;
        let bytes = vad::verified_model(vad, vad::SHA256, cancel, || {
            g.request_bytes("GET", "/gateway/v1/vad/model", &Value::Null, cancel)
        })?;
        if set(cancel) {
            return Ok(());
        }
        let detector = vad::Silero::load(bytes)?;
        let mut socket = g.voice_socket("/gateway/v1/wake-listen", cancel)?;
        let mut wake = stream::Wake::new(detector, gate, sound);
        let mut connect = || g.voice_socket("/gateway/v1/listen?request=1", cancel);
        audio::capture(sound, cancel, cancel, |frames| {
            let direct = follow_up.map(|when| Direct {
                when,
                connect: &mut connect,
            });
            wake.listen(&mut socket, frames, direct, cancel, notify)
        })
    });
    if let Err(error) = &result {
        notify(json!({"type":"error","error":error,"fatal":true}));
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn speech_uses_the_profile_voice_and_splits_long_unicode_replies_in_order() {
        let cancel = AtomicBool::new(false);
        let mut requests = vec![];
        let mut played = vec![];
        let word = "é".repeat(4001);
        speech(
            &format!("  first {word}  "),
            &cancel,
            |body| {
                requests.push(body.clone());
                Ok(audio::fixture(&[requests.len() as u8; 4]))
            },
            |wav| {
                played.push(wav);
                Ok(())
            },
        )
        .unwrap();
        assert_eq!(
            requests,
            [
                json!({"text":"first","format":"wav"}),
                json!({"text":"é".repeat(4000),"format":"wav"}),
                json!({"text":"é","format":"wav"}),
            ]
        );
        assert_eq!(
            played,
            [
                audio::fixture(&[1; 4]),
                audio::fixture(&[2; 4]),
                audio::fixture(&[3; 4])
            ]
        );
    }

    #[test]
    fn blank_or_cancelled_speech_never_plays_or_starts_more_requests() {
        let cancel = AtomicBool::new(false);
        speech("  ", &cancel, |_| panic!("requested"), |_| panic!("played")).unwrap();
        let mut requests = 0;
        speech(
            &"word ".repeat(1000),
            &cancel,
            |_| {
                requests += 1;
                cancel.store(true, Ordering::Release);
                Ok(audio::fixture(&[1; 4]))
            },
            |_| panic!("played"),
        )
        .unwrap();
        assert_eq!(requests, 1);
        let result: String = unless_cancelled(&cancel, || panic!("started")).unwrap();
        assert!(result.is_empty());
    }

    #[test]
    fn cancelling_during_a_request_discards_success_and_suppresses_shutdown_errors() {
        for reply in [Ok("stale".to_owned()), Err("closed".to_owned())] {
            let cancel = AtomicBool::new(false);
            let result = unless_cancelled(&cancel, || {
                cancel.store(true, Ordering::Release);
                reply
            });
            assert_eq!(result.unwrap(), "");
        }
    }
}
