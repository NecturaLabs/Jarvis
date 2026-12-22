//! Device lifetimes are independent of gateway latency. Nothing records to disk.
use crate::{Frame, Sound, set};
use std::{
    env,
    sync::{
        atomic::AtomicBool,
        mpsc::{self, Receiver, RecvTimeoutError},
    },
    thread,
    time::Duration,
};

#[cfg(any(target_os = "macos", windows))]
#[path = "native.rs"]
mod platform;
#[cfg(not(any(target_os = "macos", windows)))]
#[path = "helper.rs"]
mod platform;

#[cfg(not(any(target_os = "macos", windows)))]
mod apps;

#[cfg(any(target_os = "macos", windows, test))]
mod convert;

const POLL: Duration = Duration::from_millis(10);
const GRACE: Duration = Duration::from_secs(10);
const INVALID: &str = "Expected a mono or stereo 16-bit PCM WAV from the gateway.";

pub(crate) fn muted() -> bool {
    env::var("PIPEWIRE_REMOTE").as_deref() == Ok("/nonexistent")
        || env::var("PULSE_SERVER").as_deref() == Ok("unix:/nonexistent")
        || env::var("SDL_AUDIODRIVER").as_deref() == Ok("dummy")
}

pub(crate) fn check_input() -> Result<(), String> {
    if muted() {
        Err("Audio input is disabled in this environment.".into())
    } else {
        Ok(())
    }
}

pub(crate) type Frames = Receiver<Frame>;

pub(crate) fn capture<T: Default>(
    sound: Sound<'_>,
    stop: &AtomicBool,
    cancel: &AtomicBool,
    run: impl FnOnce(&Frames) -> Result<T, String>,
) -> Result<T, String> {
    check_input()?;
    if set(stop) || set(cancel) {
        return Ok(T::default());
    }
    // At most 8.2 s, covering connection setup without unbounded recording.
    let (tx, frames) = mpsc::sync_channel(256);
    match sound {
        Sound::Microphone => with_device(platform::record(tx)?, stop, cancel, || run(&frames)),
        #[cfg(not(any(target_os = "macos", windows)))]
        Sound::Apps(names) => with_device(apps::record(names, tx)?, stop, cancel, || run(&frames)),
        #[cfg(any(target_os = "macos", windows))]
        Sound::Apps(_) => Err("Hearing an app needs Linux with PipeWire.".into()),
    }
}

fn with_device<T>(
    device: impl Send,
    stop: &AtomicBool,
    cancel: &AtomicBool,
    run: impl FnOnce() -> Result<T, String>,
) -> Result<T, String> {
    thread::scope(|scope| {
        let (done, wait) = mpsc::channel::<()>();
        // Releasing PTT must close the mic even during a blocked socket call.
        thread::Builder::new()
            .spawn_scoped(scope, move || {
                while !set(stop)
                    && !set(cancel)
                    && wait.recv_timeout(POLL) == Err(RecvTimeoutError::Timeout)
                {}
                drop(device);
            })
            .map_err(|_| "Could not start the microphone worker.")?;
        let result = run();
        drop(done);
        result
    })
}

struct Wav {
    rate: u32,
    channels: u16,
    pcm: Vec<u8>,
}

impl Wav {
    fn timeout(&self) -> Duration {
        GRACE
            + Duration::from_secs_f64(
                self.pcm.len() as f64 / (2. * f64::from(self.channels) * f64::from(self.rate)),
            )
    }

    /// With silence before and after. A screen share starts recording a sound a little after it
    /// began and stops a little early (ADR 0078).
    fn padded(mut self, silence: Duration) -> Self {
        let frames = silence.as_millis() as usize * self.rate as usize / 1000;
        let bytes = frames * 2 * usize::from(self.channels);
        self.pcm.splice(..0, vec![0; bytes]);
        self.pcm.resize(self.pcm.len() + bytes, 0);
        self
    }

    fn parse(raw: &[u8]) -> Result<Self, String> {
        let word = |b: &[u8]| u16::from_le_bytes([b[0], b[1]]);
        let dword = |b: &[u8]| u32::from_le_bytes([b[0], b[1], b[2], b[3]]);
        if raw.len() < 12
            || &raw[..4] != b"RIFF"
            || &raw[8..12] != b"WAVE"
            || dword(&raw[4..]) as usize != raw.len() - 8
        {
            return Err(INVALID.into());
        }
        let mut chunks = &raw[12..];
        let mut format = None;
        let mut data = None;
        while !chunks.is_empty() {
            let header = chunks.get(..8).ok_or(INVALID)?;
            let size = dword(&header[4..]) as usize;
            let payload = &chunks[8..];
            let bytes = payload.get(..size).ok_or(INVALID)?;
            chunks = payload.get(size + (size & 1)..).ok_or(INVALID)?;
            match &header[..4] {
                b"fmt " if format.is_none() && size >= 16 => {
                    let channels = word(&bytes[2..]);
                    let rate = dword(&bytes[4..]);
                    if word(bytes) != 1
                        || !(1..=2).contains(&channels)
                        || !(8_000..=192_000).contains(&rate)
                        || word(&bytes[14..]) != 16
                        || word(&bytes[12..]) != channels * 2
                        || dword(&bytes[8..]) != rate * u32::from(channels) * 2
                    {
                        return Err(INVALID.into());
                    }
                    format = Some((rate, channels));
                }
                b"data" if data.is_none() => data = Some(bytes),
                b"fmt " | b"data" => return Err(INVALID.into()),
                _ => {}
            }
        }
        let (rate, channels) = format.ok_or(INVALID)?;
        let pcm = data.ok_or(INVALID)?;
        if pcm.is_empty() || !pcm.len().is_multiple_of(2 * usize::from(channels)) {
            return Err(INVALID.into());
        }
        Ok(Self {
            rate,
            channels,
            pcm: pcm.to_vec(),
        })
    }
}

pub(crate) fn play(wav: Vec<u8>, silence: Duration, cancel: &AtomicBool) -> Result<(), String> {
    let wav = Wav::parse(&wav)?.padded(silence);
    if set(cancel) || muted() {
        return Ok(());
    }
    platform::play(wav, cancel)
}

#[cfg(test)]
pub(crate) fn fixture(pcm: &[u8]) -> Vec<u8> {
    let mut bytes = b"RIFF\0\0\0\0WAVEJUNK\x01\0\0\0x\0fmt \x10\0\0\0\x01\0\x01\0".to_vec();
    bytes.extend_from_slice(&16_000u32.to_le_bytes());
    bytes.extend_from_slice(&32_000u32.to_le_bytes());
    bytes.extend_from_slice(b"\x02\0\x10\0data");
    bytes.extend_from_slice(&(pcm.len() as u32).to_le_bytes());
    bytes.extend_from_slice(pcm);
    let size = (bytes.len() - 8) as u32;
    bytes[4..8].copy_from_slice(&size.to_le_bytes());
    bytes
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::Ordering;

    #[test]
    fn validates_wave_chunks_before_playback() {
        let raw = fixture(&[1, 0, 255, 255]);
        let wav = Wav::parse(&raw).unwrap();
        assert_eq!((wav.rate, wav.channels), (16_000, 1));
        assert_eq!(wav.pcm, [1, 0, 255, 255]);
        for i in 0..raw.len() {
            assert!(Wav::parse(&raw[..i]).is_err());
        }
        for (i, byte) in [
            (0, 0),
            (8, 0),
            (16, 255),
            (26, 1),
            (30, 3),
            (32, 0),
            (34, 0),
            (38, 1),
            (42, 1),
            (44, 8),
            (50, 255),
        ] {
            let mut bad = raw.clone();
            bad[i] = byte;
            assert!(Wav::parse(&bad).is_err(), "byte {i}");
        }
        assert!(Wav::parse(&fixture(&[])).is_err());
        assert!(Wav::parse(&fixture(&[0])).is_err());
    }

    #[test]
    fn silence_goes_around_a_sound_and_leaves_it_whole() {
        let raw = fixture(&[1, 2, 3, 4]);
        let wav = Wav::parse(&raw).unwrap().padded(Duration::from_millis(2));
        let silence = [0; 64];
        assert_eq!(wav.pcm, [&silence[..], &[1, 2, 3, 4], &silence].concat());
        let wav = Wav::parse(&raw).unwrap().padded(Duration::ZERO);
        assert_eq!(wav.pcm, [1, 2, 3, 4]);
    }

    #[test]
    fn stops_the_device_while_the_consumer_is_blocked() {
        for release in [true, false] {
            let (tx, rx) = mpsc::channel::<()>();
            let stop = AtomicBool::new(false);
            let cancel = AtomicBool::new(false);
            with_device(tx, &stop, &cancel, || {
                (if release { &stop } else { &cancel }).store(true, Ordering::Release);
                assert_eq!(
                    rx.recv_timeout(Duration::from_secs(2)),
                    Err(RecvTimeoutError::Disconnected)
                );
                Ok(())
            })
            .unwrap();
        }
    }

    #[test]
    fn microphone_is_released_on_network_failure() {
        let (tx, rx) = mpsc::channel::<()>();
        let flag = AtomicBool::new(false);
        let result: Result<(), _> = with_device(tx, &flag, &flag, || Err("closed".into()));
        assert_eq!(result, Err("closed".to_owned()));
        assert!(rx.recv().is_err());
    }
}
