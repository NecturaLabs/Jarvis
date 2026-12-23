//! The line on a terminal that shows how far the model is loaded, so that a minute's wait never
//! looks like a hang.
//!
//! Strata has no way to ask how far a load is. Its journal and its log name each step, and one step
//! counts layers. Without a counted step the bar moves by time, held against the last load that was
//! measured. A line that Strata no longer writes leaves the bar on time alone.

use std::{
    io::{BufRead as _, BufReader, Write},
    process::{Child, Command, Stdio},
    sync::{
        Arc, LazyLock, Mutex, PoisonError,
        atomic::{AtomicBool, Ordering},
        mpsc::{self, RecvTimeoutError, Sender},
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

use regex::Regex;
use tokio::{
    runtime,
    signal::unix::{SignalKind, signal},
};

use crate::{
    contract::{CONTRACT, filled},
    place::Place,
    units::STRATA,
};

const CELLS: usize = 20;
const TICK: Duration = Duration::from_millis(250);
/// A bar that moves by time alone is never full before the load ends.
const FULL_BY_TIME: f64 = 0.95;
const SPINNER: [char; 10] = ['⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏'];
const CLEAR: &str = "\r\x1b[2K";

static COUNTED: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(&CONTRACT.loading.counted).expect("a fixed pattern"));

/// One step of a load: its words, and how far it is if it counts, from 0 to 1.
#[derive(Clone, Debug, PartialEq)]
struct Step {
    words: String,
    done: Option<f64>,
}

/// The step that a line of Strata's names.
fn step(line: &str) -> Option<Step> {
    let loading = &CONTRACT.loading;
    if let Some(found) = COUNTED.captures(line) {
        let (layer, layers) = (&found[1], &found[2]);
        let whole: f64 = layers.parse().unwrap_or(0.0);
        if whole > 0.0 {
            let words = filled(
                &loading.counted_step,
                &[("layer", layer), ("layers", layers)],
            );
            let done = Some((layer.parse().unwrap_or(0.0) / whole).min(1.0));
            return Some(Step { words, done });
        }
    }
    let line = line.to_lowercase();
    let mut steps = loading.steps.iter();
    let (_, words) = steps.find(|(marker, _)| line.contains(marker))?;
    let words = words.clone();
    Some(Step { words, done: None })
}

/// The line for a load that began `seconds` ago and is thought to take `expected`.
fn drawn(step: Option<&Step>, seconds: f64, expected: Option<f64>, frame: usize) -> String {
    let expected = expected.filter(|&expected| expected != 0.0);
    let by_time = || expected.map(|expected| (seconds / expected).min(FULL_BY_TIME));
    let done = step.and_then(|step| step.done).or_else(by_time);
    let spin = SPINNER[frame % SPINNER.len()];
    let words = step.map_or(&CONTRACT.loading.unnamed_step, |step| &step.words);
    let of = expected.map(|expected| format!(" of about {expected:.0} s"));
    let took = format!("{seconds:.0} s{}", of.unwrap_or_default());
    let Some(done) = done else {
        return format!("{spin} {words} · {took}");
    };
    #[expect(
        clippy::cast_possible_truncation,
        clippy::cast_sign_loss,
        clippy::cast_precision_loss,
        reason = "from 0 to the number of cells"
    )]
    let full = ((done * CELLS as f64).round_ties_even() as usize).min(CELLS);
    let bar = "█".repeat(full) + &"░".repeat(CELLS - full);
    format!("{spin} [{bar}] {words} · {took}")
}

/// The line, drawn until this is dropped.
pub struct Bar {
    readers: Vec<Child>,
    /// Dropped to end the drawing.
    end: Option<Sender<()>>,
    drawing: Option<JoinHandle<()>>,
}

impl Bar {
    /// Shows a load of the model server on `out`, a terminal. It follows the server's journal and
    /// the engine's own log, which alone has the counted steps.
    pub fn of_server(place: &Place, expected: Option<f64>, out: Box<dyn Write + Send>) -> Self {
        let mut journal = Command::new("journalctl");
        journal.args(["--user", "-u", STRATA, "-o", "cat", "-f", "-n", "0"]);
        let mut log = Command::new("tail");
        log.args(["-F", "-n", "0", &place.strata_log()]);
        let commands = [journal, log].map(|mut command| {
            command.env("PATH", &place.search);
            command
        });
        Self::over(commands, expected, out)
    }

    /// Shows the steps that the lines of these programs name. One that cannot be started is left
    /// out.
    fn over(
        commands: impl IntoIterator<Item = Command>,
        expected: Option<f64>,
        mut out: Box<dyn Write + Send>,
    ) -> Self {
        let now = Arc::new(Mutex::new(None));
        let mut readers = Vec::new();
        for mut command in commands {
            command.stdin(Stdio::null()).stderr(Stdio::null());
            let Ok(mut child) = command.stdout(Stdio::piped()).spawn() else {
                continue;
            };
            if let Some(lines) = child.stdout.take() {
                let now = Arc::clone(&now);
                // It ends with the program, which `drop` stops.
                thread::spawn(move || {
                    let lines = BufReader::new(lines).split(b'\n').map_while(Result::ok);
                    for line in lines {
                        if let Some(step) = step(&String::from_utf8_lossy(&line)) {
                            *now.lock().unwrap_or_else(PoisonError::into_inner) = Some(step);
                        }
                    }
                });
            }
            readers.push(child);
        }
        let (end, ended) = mpsc::channel::<()>();
        let drawing = thread::spawn(move || {
            let began = Instant::now();
            let mut frame = 0;
            while ended.recv_timeout(TICK) == Err(RecvTimeoutError::Timeout) {
                let step = now.lock().unwrap_or_else(PoisonError::into_inner).clone();
                let seconds = began.elapsed().as_secs_f64();
                let line = drawn(step.as_ref(), seconds, expected, frame);
                let _ = write!(out, "{CLEAR}{line}").and_then(|()| out.flush());
                frame += 1;
            }
            let _ = write!(out, "{CLEAR}").and_then(|()| out.flush());
        });
        Self {
            readers,
            end: Some(end),
            drawing: Some(drawing),
        }
    }
}

impl Drop for Bar {
    fn drop(&mut self) {
        for reader in &mut self.readers {
            let _ = reader.kill();
            let _ = reader.wait();
        }
        self.end.take();
        if let Some(drawing) = self.drawing.take() {
            let _ = drawing.join();
        }
    }
}

/// Becomes true when the user presses Ctrl+C, which from now on ends a wait and not the program.
pub fn interrupted() -> Arc<AtomicBool> {
    let pressed = Arc::new(AtomicBool::new(false));
    let seen = Arc::clone(&pressed);
    let (ready, waits) = mpsc::channel();
    thread::spawn(move || {
        let runtime = runtime::Builder::new_current_thread().enable_io().build();
        let Ok(runtime) = runtime else {
            return;
        };
        runtime.block_on(async {
            let Ok(mut signal) = signal(SignalKind::interrupt()) else {
                return;
            };
            let _ = ready.send(());
            while signal.recv().await.is_some() {
                seen.store(true, Ordering::Relaxed);
            }
        });
    });
    let _ = waits.recv();
    pressed
}

#[cfg(test)]
mod tests {
    use super::*;

    fn named(words: &str, done: Option<f64>) -> Option<Step> {
        let words = words.to_owned();
        Some(Step { words, done })
    }

    #[test]
    fn a_line_names_a_step() {
        let counted = "strata: copied cache complement through layer 12/48";
        let words = "Copying experts, layer 12 of 48";
        assert_eq!(step(counted), named(words, Some(0.25)));
        let filling = "Filling the GPU's expert cache (8.1 GiB)";
        assert_eq!(
            step(filling),
            named("Filling the graphics card's cache", None)
        );
        assert_eq!(step("copied cache complement through layer 1/0"), None);
        assert_eq!(step("GET /health 200"), None);
    }

    /// Each line is what `loadbar.render` gives.
    #[test]
    fn the_line_is_drawn_as_in_python() {
        let counted = named("Copying experts, layer 12 of 48", Some(0.25));
        let plain = named("Almost ready", None);
        for (step, seconds, expected, frame, line) in [
            (
                &counted,
                12.4,
                Some(61.0),
                0,
                "⠋ [█████░░░░░░░░░░░░░░░] Copying experts, layer 12 of 48 · 12 s of about 61 s",
            ),
            (
                &plain,
                30.0,
                Some(60.0),
                11,
                "⠙ [██████████░░░░░░░░░░] Almost ready · 30 s of about 60 s",
            ),
            (
                &plain,
                90.0,
                Some(60.0),
                2,
                "⠹ [███████████████████░] Almost ready · 90 s of about 60 s",
            ),
            (&None, 2.5, None, 3, "⠸ Loading the model · 2 s"),
        ] {
            assert_eq!(drawn(step.as_ref(), seconds, expected, frame), line);
        }
    }

    #[derive(Clone, Default)]
    struct Screen(Arc<Mutex<Vec<u8>>>);

    impl Write for Screen {
        fn write(&mut self, data: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().write(data)
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn it_follows_the_lines_and_clears_its_own_at_the_end() {
        let screen = Screen::default();
        let shown = || String::from_utf8(screen.0.lock().unwrap().clone()).unwrap();
        let mut says = Command::new("/bin/sh");
        says.args(["-c", "echo starting the engine; exec /bin/sleep 60"]);
        let missing = Command::new("/nonexistent/program");
        let bar = Bar::over([says, missing], None, Box::new(screen.clone()));
        let until = Instant::now() + Duration::from_secs(10);
        while !shown().contains("Starting the engine") && Instant::now() < until {
            thread::sleep(Duration::from_millis(10));
        }
        let began = Instant::now();
        drop(bar);
        assert!(
            began.elapsed() < Duration::from_secs(5),
            "the program was not stopped"
        );
        assert!(shown().contains(" Starting the engine · "));
        assert!(shown().ends_with(CLEAR));
    }
}
