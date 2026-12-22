//! The same public Silero VAD v6 model and 32 ms framing as the Python client.
use crate::{Frame, RATE, SAMPLES, set};
use jarvis_contracts::{Json, LIMITS};
use rten::{Model, RunOptions, ThreadPool};
use rten_tensor::{NdTensor, prelude::*};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    collections::VecDeque,
    fs::{self, File},
    io::{Read, Write},
    path::Path,
    sync::atomic::AtomicBool,
};

pub(crate) const SHA256: &str = DETECTOR.at("sha256").words();
const DETECTOR: Json = LIMITS.at("speech_detector");
const CONTEXT: usize = DETECTOR.at("context_samples").whole();
const BURST: Json = LIMITS.at("speech_burst");
const THRESHOLD: f64 = BURST.at("thresh").number();
const NEGATIVE: f64 = BURST.at("neg_thresh").number();
const PRE_ROLL: f64 = BURST.at("pre_roll_s").number();
const HANGOVER: f64 = BURST.at("hangover_s").number();
const MODEL_LIMIT: u64 = 16 * 1024 * 1024;

fn sha256(data: &[u8]) -> String {
    use std::fmt::Write;
    let mut hex = String::with_capacity(64);
    for byte in Sha256::digest(data) {
        write!(hex, "{byte:02x}").expect("writing to a string cannot fail");
    }
    hex
}

fn cached(path: &Path) -> Option<Vec<u8>> {
    let meta = path.symlink_metadata().ok()?;
    if !meta.is_file() || meta.len() > MODEL_LIMIT {
        return None;
    }
    let mut bytes = Vec::new();
    File::open(path)
        .ok()?
        .take(MODEL_LIMIT + 1)
        .read_to_end(&mut bytes)
        .ok()?;
    Some(bytes)
}

// Load these exact bytes into RTen. Reopening the cache after checking its
// digest could run a different file if another process replaced it.
pub(crate) fn verified_model(
    path: &Path,
    digest: &str,
    cancel: &AtomicBool,
    fetch: impl FnOnce() -> Result<Vec<u8>, String>,
) -> Result<Vec<u8>, String> {
    let verified = |data: &[u8]| sha256(data) == digest;
    if let Some(bytes) = cached(path).filter(|b| verified(b)) {
        return Ok(bytes);
    }
    let bytes = fetch()?;
    if !verified(&bytes) {
        return Err("Silero VAD model failed SHA-256 verification.".into());
    }
    if set(cancel) {
        return Err("Request cancelled.".into());
    }
    let dir = path.parent().ok_or("Invalid Silero VAD cache path.")?;
    let save = || -> std::io::Result<()> {
        fs::create_dir_all(dir)?;
        let mut file = tempfile::NamedTempFile::new_in(dir)?;
        file.write_all(&bytes)?;
        file.as_file().sync_all()?;
        file.persist(path)?;
        Ok(())
    };
    save().map_err(|e| format!("Could not cache Silero VAD: {e}"))?;
    Ok(bytes)
}

pub(crate) trait Detector {
    fn score(&mut self, frame: &Frame) -> Result<f32, String>;
    fn reset(&mut self);
}

pub(crate) struct Silero {
    model: Model,
    options: RunOptions,
    state: NdTensor<f32, 3>,
    context: [f32; CONTEXT],
}

impl Silero {
    pub(crate) fn load(bytes: Vec<u8>) -> Result<Self, String> {
        let model = Model::load(bytes).map_err(|e| format!("Could not load Silero VAD: {e}"))?;
        let mut detector = Self {
            model,
            options: RunOptions::default()
                .with_thread_pool(Some(ThreadPool::with_num_threads(1).into())),
            state: NdTensor::zeros([2, 1, 128]),
            context: [0.; CONTEXT],
        };
        // Verify the runtime and graph before opening a microphone.
        detector.score(&[0; SAMPLES * 2])?;
        detector.reset();
        Ok(detector)
    }

    fn infer(&mut self, frame: &Frame) -> Result<f32, Box<dyn std::error::Error>> {
        let input = samples(&self.context, frame);
        let model = &self.model;
        let [prob, state] = model.run_n(
            vec![
                (model.node_id("input")?, input.view().into()),
                (model.node_id("state")?, self.state.view().into()),
                // RTen represents ONNX int64 scalars as int32.
                (model.node_id("sr")?, NdTensor::from(RATE as i32).into()),
            ],
            [model.node_id("output")?, model.node_id("stateN")?],
            Some(self.options.clone()),
        )?;
        let prob: NdTensor<f32, 2> = prob.try_into()?;
        self.state = state.try_into()?;
        self.context
            .copy_from_slice(&input.data().ok_or("non-contiguous input")?[SAMPLES..]);
        Ok(*prob.get([0, 0]).ok_or("missing speech probability")?)
    }
}

fn samples(context: &[f32; CONTEXT], frame: &Frame) -> NdTensor<f32, 2> {
    let data: Vec<_> = context
        .iter()
        .copied()
        .chain(
            frame
                .as_chunks::<2>()
                .0
                .iter()
                .map(|&s| f32::from(i16::from_le_bytes(s)) / 32768.),
        )
        .collect();
    NdTensor::from_data([1, SAMPLES + CONTEXT], data)
}

impl Detector for Silero {
    fn score(&mut self, frame: &Frame) -> Result<f32, String> {
        self.infer(frame)
            .map_err(|e| format!("Silero VAD failed: {e}"))
    }

    fn reset(&mut self) {
        self.state = NdTensor::zeros([2, 1, 128]);
        self.context.fill(0.);
    }
}

pub(crate) enum Burst {
    Silence,
    Start(VecDeque<Frame>),
    Continue,
    End,
}

pub(crate) struct Gate {
    threshold: f32,
    negative: f32,
    pre_roll: usize,
    hangover: usize,
    recent: VecDeque<Frame>,
    active: bool,
    quiet: usize,
}

impl Gate {
    pub(crate) fn new(params: &Value) -> Result<Self, String> {
        let read = |key: &str, fallback: f64| -> Result<f64, String> {
            match params.get(key) {
                None => Ok(fallback),
                Some(v) => v.as_f64().ok_or_else(|| "Invalid VAD settings.".into()),
            }
        };
        let threshold = read("thresh", THRESHOLD)?;
        let negative = read("neg_thresh", NEGATIVE)?;
        let pre_roll = read("pre_roll_s", PRE_ROLL)?;
        let hangover = read("hangover_s", HANGOVER)?;
        // Server tuning may narrow the local privacy boundary, never turn
        // silence into a continuous upload or enlarge the idle audio buffer.
        if !(THRESHOLD..=1.).contains(&threshold)
            || !(NEGATIVE..=threshold).contains(&negative)
            || !(0.0..=PRE_ROLL).contains(&pre_roll)
            || !(0.0..=HANGOVER).contains(&hangover)
        {
            return Err("Unsafe VAD settings from the gateway.".into());
        }
        let chunks = |s: f64| ((s * RATE as f64 / SAMPLES as f64).ceil() as usize).max(1);
        Ok(Self {
            threshold: threshold as f32,
            negative: negative as f32,
            pre_roll: chunks(pre_roll),
            hangover: chunks(hangover),
            recent: VecDeque::new(),
            active: false,
            quiet: 0,
        })
    }

    pub(crate) fn reset(&mut self) {
        self.recent.clear();
        self.active = false;
        self.quiet = 0;
    }

    pub(crate) fn feed(&mut self, frame: &Frame, score: f32) -> Result<Burst, String> {
        if !(0.0..=1.).contains(&score) {
            return Err("Silero VAD returned an invalid speech probability.".into());
        }
        if !self.active {
            if self.recent.len() == self.pre_roll {
                self.recent.pop_front();
            }
            self.recent.push_back(*frame);
            if score < self.threshold {
                return Ok(Burst::Silence);
            }
            self.active = true;
            return Ok(Burst::Start(std::mem::take(&mut self.recent)));
        }
        if score >= self.negative {
            self.quiet = 0;
        } else {
            self.quiet += 1;
            if self.quiet >= self.hangover {
                self.reset();
                return Ok(Burst::End);
            }
        }
        Ok(Burst::Continue)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::sync::atomic::Ordering;

    #[test]
    fn cache_rejects_bad_downloads_repairs_corruption_and_reuses_verified_bytes() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("vad").join("silero_vad.onnx");
        let cancel = AtomicBool::new(false);
        let fixture = b"synthetic test data";
        let digest = sha256(fixture);
        assert_eq!(
            sha256(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert!(
            verified_model(&path, SHA256, &cancel, || Ok(fixture.to_vec()))
                .unwrap_err()
                .contains("SHA-256")
        );
        assert!(!path.exists());
        let fetch = || Ok(fixture.to_vec());
        assert_eq!(
            verified_model(&path, &digest, &cancel, fetch).unwrap(),
            fixture
        );
        fs::write(&path, b"old").unwrap();
        assert!(verified_model(&path, &digest, &cancel, || Ok(b"bad".to_vec())).is_err());
        assert_eq!(fs::read(&path).unwrap(), b"old");
        assert_eq!(
            verified_model(&path, &digest, &cancel, fetch).unwrap(),
            fixture
        );
        assert_eq!(fs::read(&path).unwrap(), fixture);
        assert_eq!(
            verified_model(&path, &digest, &cancel, || panic!("downloaded twice")).unwrap(),
            fixture
        );
    }

    #[test]
    fn cancellation_during_download_preserves_cache() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("vad");
        fs::write(&path, b"old").unwrap();
        let cancel = AtomicBool::new(false);
        assert!(
            verified_model(&path, &sha256(b"new"), &cancel, || {
                cancel.store(true, Ordering::Release);
                Ok(b"new".to_vec())
            })
            .is_err()
        );
        assert_eq!(fs::read(path).unwrap(), b"old");
    }

    #[test]
    fn model_input_has_context_and_normalized_signed_little_endian_samples() {
        let mut frame = [0; SAMPLES * 2];
        frame[..6].copy_from_slice(&[0, 128, 255, 127, 0, 64]);
        let input = samples(&[0.25; CONTEXT], &frame);
        assert_eq!(input.shape(), [1, 576]);
        let data = input.data().unwrap();
        assert_eq!(&data[..64], &[0.25; 64]);
        assert_eq!(&data[64..67], &[-1., 32767. / 32768., 0.5]);
    }

    #[test]
    fn default_hysteresis_includes_exactly_25_pre_roll_and_32_hangover_windows() {
        let mut gate = Gate::new(&Value::Null).unwrap();
        for i in 0..30 {
            assert!(matches!(gate.feed(&[i; 1024], 0.249), Ok(Burst::Silence)));
        }
        let Burst::Start(recent) = gate.feed(&[30; 1024], 0.25).unwrap() else {
            panic!()
        };
        assert_eq!(recent.len(), 25);
        assert_eq!(recent.front(), Some(&[6; 1024]));
        assert_eq!(recent.back(), Some(&[30; 1024]));
        for _ in 0..31 {
            assert!(matches!(gate.feed(&[0; 1024], 0.), Ok(Burst::Continue)));
        }
        assert!(matches!(gate.feed(&[1; 1024], 0.125), Ok(Burst::Continue)));
        for _ in 0..31 {
            assert!(matches!(gate.feed(&[0; 1024], 0.124), Ok(Burst::Continue)));
        }
        assert!(matches!(gate.feed(&[0; 1024], 0.), Ok(Burst::End)));
        assert!(matches!(gate.feed(&[0; 1024], 0.), Ok(Burst::Silence)));
    }

    #[test]
    fn shared_cases_end_and_start_bursts_as_the_page_does() {
        let cases: Value =
            serde_json::from_str(include_str!("../../../contracts/cases/speech_burst.json"))
                .unwrap();
        for case in cases["tuning"].as_array().unwrap() {
            assert_eq!(Gate::new(&case["vad"]).is_ok(), case["safe"], "{case}");
        }
        for case in cases["bursts"].as_array().unwrap() {
            let mut gate = Gate::new(&case["vad"]).unwrap();
            let chunks: Vec<_> = case["scores"]
                .as_array()
                .unwrap()
                .iter()
                .map(|score| {
                    match gate
                        .feed(&[0; 1024], score.as_f64().unwrap() as f32)
                        .unwrap()
                    {
                        Burst::Silence => "quiet".to_owned(),
                        Burst::Start(recent) => format!("start with {}", recent.len()),
                        Burst::Continue => "speech".into(),
                        Burst::End => "end".into(),
                    }
                })
                .collect();
            assert_eq!(json!(chunks), case["chunks"]);
        }
    }

    #[test]
    fn malformed_settings_or_output_cannot_open_the_gate() {
        for bad in [
            json!({"thresh":0}),
            json!({"neg_thresh":0}),
            json!({"pre_roll_s":999}),
            json!({"hangover_s":100}),
            json!({"thresh":"loud"}),
        ] {
            assert!(Gate::new(&bad).is_err());
        }
        let mut gate = Gate::new(&Value::Null).unwrap();
        for bad in [f32::NAN, f32::INFINITY, -0.1, 1.2] {
            assert!(gate.feed(&[0; 1024], bad).is_err());
        }
    }
}
