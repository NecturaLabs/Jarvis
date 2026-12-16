//! CoreAudio on macOS and WASAPI on Windows. CPAL is not a Linux dependency.
use super::{
    GRACE, POLL, Wav,
    convert::{Downmix, Playback},
};
use crate::{Frame, set};
use cpal::{
    Device, Error, ErrorKind, FromSample, Sample, SampleFormat, SizedSample, Stream, StreamConfig,
    SupportedStreamConfig,
    traits::{DeviceTrait, HostTrait, StreamTrait},
};
use std::{
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
        mpsc::SyncSender,
    },
    thread,
    time::{Duration, Instant},
};

fn failed(err: Error) -> bool {
    !matches!(err.kind(), ErrorKind::Xrun | ErrorKind::RealtimeDenied)
}

fn valid(config: &SupportedStreamConfig) -> Result<(), String> {
    if config.channels() == 0 || !(8_000..=384_000).contains(&config.sample_rate()) {
        return Err("Unsupported audio device configuration.".into());
    }
    Ok(())
}

pub(super) fn record(tx: SyncSender<Frame>) -> Result<Stream, String> {
    let device = cpal::default_host()
        .default_input_device()
        .ok_or("No default microphone.")?;
    let cfg = device
        .default_input_config()
        .map_err(|_| "Could not read the microphone format.")?;
    valid(&cfg)?;
    let stream = match cfg.sample_format() {
        SampleFormat::F32 => input::<f32>(&device, cfg.config(), tx),
        SampleFormat::I16 => input::<i16>(&device, cfg.config(), tx),
        SampleFormat::I32 => input::<i32>(&device, cfg.config(), tx),
        SampleFormat::I24 => input::<cpal::I24>(&device, cfg.config(), tx),
        _ => return Err("Unsupported microphone sample format.".into()),
    }
    .map_err(|_| "Could not open the microphone. Check microphone permission.")?;
    stream
        .play()
        .map_err(|_| "Could not start microphone capture.")?;
    Ok(stream)
}

fn input<T: SizedSample>(
    device: &Device,
    cfg: StreamConfig,
    tx: SyncSender<Frame>,
) -> Result<Stream, Error>
where
    f32: FromSample<T>,
{
    let channels = usize::from(cfg.channels);
    let mut mix = Downmix::new(cfg.sample_rate);
    let mut sender = Some(tx);
    let broken = Arc::new(AtomicBool::new(false));
    let error = broken.clone();
    device.build_input_stream(
        cfg,
        move |buffer: &[T], _| {
            if set(&broken) {
                sender.take();
                return;
            }
            for frame in buffer.chunks_exact(channels) {
                let mono =
                    frame.iter().map(|&v| f32::from_sample(v)).sum::<f32>() / channels as f32;
                mix.push(mono, |pcm| {
                    if let Some(tx) = &sender
                        && tx.try_send(pcm).is_err()
                    {
                        sender.take();
                    }
                });
            }
        },
        move |err| {
            if failed(err) {
                error.store(true, Ordering::Release);
            }
        },
        Some(GRACE),
    )
}

pub(super) fn play(wav: Wav, cancel: &AtomicBool) -> Result<(), String> {
    let device = cpal::default_host()
        .default_output_device()
        .ok_or("No default speaker.")?;
    let cfg = device
        .default_output_config()
        .map_err(|_| "Could not read the speaker format.")?;
    valid(&cfg)?;
    match cfg.sample_format() {
        SampleFormat::F32 => output::<f32>(&device, cfg.config(), wav, cancel),
        SampleFormat::I16 => output::<i16>(&device, cfg.config(), wav, cancel),
        SampleFormat::I32 => output::<i32>(&device, cfg.config(), wav, cancel),
        SampleFormat::I24 => output::<cpal::I24>(&device, cfg.config(), wav, cancel),
        _ => Err("Unsupported speaker sample format.".into()),
    }
}

fn output<T: SizedSample + FromSample<f32>>(
    device: &Device,
    cfg: StreamConfig,
    wav: Wav,
    cancel: &AtomicBool,
) -> Result<(), String> {
    let timeout = wav.timeout();
    let channels = usize::from(cfg.channels);
    let rate = cfg.sample_rate;
    let mut source = Playback::new(wav, rate);
    let complete = Arc::new(AtomicBool::new(false));
    let broken = Arc::new(AtomicBool::new(false));
    let done = complete.clone();
    let error = broken.clone();
    let mut drain = None;
    let stream = device
        .build_output_stream(
            cfg,
            move |buffer: &mut [T], info| {
                if let Some(end) = drain {
                    if info.timestamp().callback >= end {
                        done.store(true, Ordering::Release);
                    }
                    return;
                }
                for (i, frame) in buffer.chunks_exact_mut(channels).enumerate() {
                    let Some([l, r]) = source.next() else {
                        let duration = Duration::from_secs_f64(i as f64 / f64::from(rate));
                        drain = info.timestamp().playback.checked_add(duration);
                        return;
                    };
                    if channels == 1 {
                        frame[0] = T::from_sample((l + r) * 0.5);
                    } else {
                        frame[0] = T::from_sample(l);
                        frame[1] = T::from_sample(r);
                    }
                }
            },
            move |err| {
                if failed(err) {
                    error.store(true, Ordering::Release);
                }
            },
            Some(GRACE),
        )
        .map_err(|_| "Could not open the speaker.")?;
    if set(cancel) {
        return Ok(());
    }
    stream
        .play()
        .map_err(|_| "Could not start audio playback.")?;
    let start = Instant::now();
    while !set(cancel) && !set(&complete) {
        if set(&broken) || start.elapsed() >= timeout {
            return Err("Audio playback stopped unexpectedly.".into());
        }
        thread::sleep(POLL);
    }
    Ok(())
}
