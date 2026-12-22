//! Static musl builds cannot load the host's audio libraries. Use a native
//! audio client from a system directory with a raw PCM pipe, without a shell.
use super::{POLL, Wav};
use crate::{Frame, RATE, SAMPLES, set};
use std::{
    io::{Read, Write},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{atomic::AtomicBool, mpsc::SyncSender},
    thread::{self, JoinHandle},
    time::Instant,
};

/// What Jarvis plays is called, so that a mixer shows it and it never hears itself.
pub(super) const NAME: &str = "Jarvis";

pub(super) fn tool(name: &str) -> Option<PathBuf> {
    ["/usr/bin", "/bin", "/usr/local/bin"]
        .map(|dir| Path::new(dir).join(name))
        .into_iter()
        .find(|program| program.is_file())
}

fn command(record: bool, rate: u32, channels: u16) -> Result<Command, String> {
    for name in ["pw-cat", "pacat"] {
        let Some(program) = tool(name) else {
            continue;
        };
        let mut cmd = Command::new(program);
        cmd.arg(if record { "--record" } else { "--playback" })
            .arg("--raw")
            .arg(format!("--rate={rate}"))
            .arg(format!("--channels={channels}"));
        if name == "pw-cat" {
            cmd.args(["--format=s16", "--latency=32ms"]);
            if !record {
                cmd.arg("-P");
                cmd.arg(format!(
                    "{{ node.name = {NAME} application.name = {NAME} media.name = {NAME} }}"
                ));
            }
            cmd.arg("-");
        } else {
            cmd.args(["--format=s16le", "--latency-msec=32"]);
            cmd.arg(format!("--client-name={NAME}"));
        }
        cmd.stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        return Ok(cmd);
    }
    Err("Audio needs pw-cat (PipeWire) or pacat (PulseAudio).".into())
}

/// A program that ends with this value.
pub(super) struct Helper(pub(super) Child);

impl Drop for Helper {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

pub(super) struct Input {
    device: Option<Helper>,
    reader: Option<JoinHandle<()>>,
}

impl Drop for Input {
    fn drop(&mut self) {
        // Killing the recorder closes its pipe and unblocks read_exact.
        self.device.take();
        if let Some(reader) = self.reader.take() {
            let _ = reader.join();
        }
    }
}

/// Hand on each whole frame until the input ends or nobody takes them.
pub(super) fn read(mut input: impl Read, mut take: impl FnMut(Frame) -> bool) {
    let mut frame = [0; SAMPLES * 2];
    while input.read_exact(&mut frame).is_ok() && take(frame) {}
}

pub(super) fn record(tx: SyncSender<Frame>) -> Result<Input, String> {
    start_input(command(true, RATE as u32, 1)?, tx)
}

fn start_input(mut cmd: Command, tx: SyncSender<Frame>) -> Result<Input, String> {
    let mut device = Helper(
        cmd.stdout(Stdio::piped())
            .spawn()
            .map_err(|_| "Could not start the microphone recorder.")?,
    );
    let input = device
        .0
        .stdout
        .take()
        .ok_or("Could not read the microphone.")?;
    let reader = thread::Builder::new()
        .spawn(move || read(input, |frame| tx.try_send(frame).is_ok()))
        .map_err(|_| "Could not start the microphone reader.")?;
    Ok(Input {
        device: Some(device),
        reader: Some(reader),
    })
}

pub(super) fn play(wav: Wav, cancel: &AtomicBool) -> Result<(), String> {
    output(command(false, wav.rate, wav.channels)?, wav, cancel)
}

fn output(mut cmd: Command, wav: Wav, cancel: &AtomicBool) -> Result<(), String> {
    const FAILED: &str = "Audio playback failed. Check the default output device.";
    let timeout = wav.timeout();
    let mut device = Helper(cmd.stdin(Stdio::piped()).spawn().map_err(|_| FAILED)?);
    let mut input = device.0.stdin.take().ok_or(FAILED)?;
    thread::scope(|scope| {
        let writer = thread::Builder::new()
            .spawn_scoped(scope, move || input.write_all(&wav.pcm))
            .map_err(|_| FAILED)?;
        let start = Instant::now();
        // Drop the process inside the scope, before joining a blocked writer.
        let mut player = device;
        loop {
            if set(cancel) {
                return Ok(());
            }
            if let Some(status) = player.0.try_wait().map_err(|_| FAILED)? {
                return if status.success() && matches!(writer.join(), Ok(Ok(()))) {
                    Ok(())
                } else {
                    Err(FAILED.into())
                };
            }
            if start.elapsed() > timeout {
                return Err("Audio playback timed out.".into());
            }
            thread::sleep(POLL);
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, sync::mpsc, time::Duration};

    #[test]
    fn native_pipe_transports_only_pcm_and_ignores_partial_frames() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("pcm");
        let raw = super::super::fixture(&[23; 1026]);
        let wav = Wav::parse(&raw).unwrap();
        let mut sink = Command::new("/bin/cat");
        sink.stdout(fs::File::create(&path).unwrap());
        output(sink, wav, &AtomicBool::new(false)).unwrap();
        assert_eq!(fs::read(&path).unwrap(), [23; 1026]);
        let mut input = Command::new("/bin/cat");
        input.arg(path);
        let (tx, rx) = mpsc::sync_channel(2);
        let _device = start_input(input, tx).unwrap();
        assert_eq!(rx.recv_timeout(Duration::from_secs(2)).unwrap(), [23; 1024]);
        assert!(rx.recv().is_err());
    }

    #[test]
    fn cancelled_playback_releases_the_pipe_even_if_the_reader_stalls() {
        let pcm = vec![0; 1024 * 1024];
        let wav = Wav {
            rate: 16_000,
            channels: 1,
            pcm,
        };
        let mut stalled = Command::new("/bin/sleep");
        stalled.arg("15");
        let start = Instant::now();
        output(stalled, wav, &AtomicBool::new(true)).unwrap();
        assert!(start.elapsed() < Duration::from_secs(3));
    }

    #[test]
    fn failed_player_and_missing_recorder_are_recoverable() {
        let wav = Wav::parse(&super::super::fixture(&[0; 100])).unwrap();
        assert!(output(Command::new("/bin/false"), wav, &AtomicBool::new(false)).is_err());
        let (tx, _) = mpsc::sync_channel(2);
        assert!(start_input(Command::new("/nonexistent/recorder"), tx).is_err());
    }
}
