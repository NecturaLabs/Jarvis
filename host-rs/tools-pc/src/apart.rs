//! Regular expressions matched in a process of their own, so that one that never ends can be ended.
//!
//! No count of steps bounds every expression: `(?:(?=)){4000000000}` takes none back. The process is
//! this program, started again as `jarvis-tools match`. It gets an expression and then the lines of
//! one file after another, all after the rules for files were applied, and opens nothing itself.

use std::{
    io::{self, BufRead as _, BufReader, PipeReader, PipeWriter, Read as _, Write as _},
    os::fd::AsFd as _,
    path::Path,
    process::{Child, Command, Stdio},
    time::{Duration, Instant},
};

use jarvis_system::scope::Stop;
use rustix::{
    event::{PollFd, PollFlags, Timespec, poll},
    io::Errno,
    process::{Resource, Rlimit, Signal, set_parent_process_death_signal, setrlimit},
};
use serde::{Deserialize, Serialize, de::DeserializeOwned};

use crate::{
    failed::Failed,
    pattern::{Matcher, TooLong},
};

/// The argument that starts this program as the one that matches.
pub const COMMAND: &str = "match";
/// Seconds of work and bytes of memory for one search, should nobody end the process.
const WORK: u64 = 30;
const MEMORY: u64 = 2 << 30;
/// How often a search that waits looks whether it was stopped.
const CHECK: Duration = Duration::from_millis(100);

#[derive(Deserialize, Serialize)]
struct Asked {
    pattern: String,
    fold: bool,
}

#[derive(Deserialize, Serialize)]
struct Lines {
    lines: Vec<String>,
    most: usize,
}

/// The lines that match, each with the character where, and how many took too long to say.
#[derive(Debug, Default, Deserialize, Serialize)]
pub struct Hits {
    pub hits: Vec<(usize, usize)>,
    pub too_slow: usize,
}

/// How long a search may go on.
#[derive(Clone, Copy)]
pub struct Limit<'a> {
    pub until: Instant,
    /// Set when nobody waits any more.
    pub stop: &'a Stop,
}

impl Limit<'_> {
    pub fn is_over(&self) -> bool {
        self.stop.is_set() || Instant::now() > self.until
    }
}

/// No answer came: the time was up, or the process ended.
#[derive(Debug)]
pub struct Gone;

impl From<io::Error> for Gone {
    fn from(_: io::Error) -> Self {
        Self
    }
}

pub struct Apart {
    ask: PipeWriter,
    answers: PipeReader,
    process: Option<Child>,
}

impl Apart {
    /// Starts `program` for one expression, which it may refuse.
    pub fn start(
        program: &Path,
        pattern: &str,
        fold: bool,
        limit: Limit<'_>,
    ) -> Result<Result<Self, Failed>, Gone> {
        let (theirs, ask) = io::pipe()?;
        let (answers, back) = io::pipe()?;
        let process = Self::process(program, theirs, back)?;
        let mut apart = Self {
            ask,
            answers,
            process,
        };
        let pattern = pattern.to_owned();
        let refused: Option<Failed> = apart.asked(&Asked { pattern, fold }, limit)?;
        Ok(refused.map_or(Ok(apart), Err))
    }

    fn process(program: &Path, asked: PipeReader, answer: PipeWriter) -> io::Result<Option<Child>> {
        #[cfg(test)] // a test of this library has no such program
        if program.as_os_str().is_empty() {
            std::thread::spawn(|| serve(asked, answer));
            return Ok(None);
        }
        let mut program = Command::new(program);
        program.arg(COMMAND).env_clear().current_dir("/");
        program.stdin(asked).stdout(answer).stderr(Stdio::null());
        program.spawn().map(Some)
    }

    /// Looks through the lines of one file, for at most `most` that match.
    pub fn matching(
        &mut self,
        lines: Vec<String>,
        most: usize,
        limit: Limit<'_>,
    ) -> Result<Hits, Gone> {
        self.asked(&Lines { lines, most }, limit)
    }

    fn asked<T: DeserializeOwned>(
        &mut self,
        what: &impl Serialize,
        limit: Limit<'_>,
    ) -> Result<T, Gone> {
        let mut line = serde_json::to_vec(what).map_err(io::Error::from)?;
        line.push(b'\n');
        self.ask.write_all(&line)?; // it reads a line to its end before it does anything
        let mut answer = Vec::new();
        let mut chunk = [0; 16 * 1024];
        while answer.last() != Some(&b'\n') {
            if limit.is_over() {
                return Err(Gone);
            }
            let wait = Timespec::try_from(CHECK).map_err(|_| Gone)?;
            let ready = PollFd::new(&self.answers, PollFlags::IN);
            match poll(&mut [ready], Some(&wait)) {
                Ok(0) | Err(Errno::INTR) => continue,
                ready => ready.map_err(io::Error::from)?,
            };
            match self.answers.read(&mut chunk)? {
                0 => return Err(Gone),
                count => answer.extend_from_slice(&chunk[..count]),
            }
        }
        Ok(serde_json::from_slice(&answer).map_err(io::Error::from)?)
    }
}

impl Drop for Apart {
    fn drop(&mut self) {
        if let Some(process) = &mut self.process {
            let _ = process.kill();
            let _ = process.wait();
        }
    }
}

/// Answers a search on the standard input and output, until it hangs up. The process does nothing
/// else.
pub fn run() -> io::Result<()> {
    set_parent_process_death_signal(Some(Signal::KILL))?;
    for (what, most) in [(Resource::Cpu, WORK), (Resource::As, MEMORY)] {
        let most = Some(most);
        let limit = Rlimit {
            current: most,
            maximum: most,
        };
        setrlimit(what, limit)?;
    }
    let asked = io::stdin().as_fd().try_clone_to_owned()?;
    let answer = io::stdout().as_fd().try_clone_to_owned()?;
    serve(asked.into(), answer.into())
}

fn serve(asked: PipeReader, mut answer: PipeWriter) -> io::Result<()> {
    let mut asked = BufReader::new(asked).lines();
    let Some(first) = asked.next() else {
        return Ok(());
    };
    let Asked { pattern, fold } = serde_json::from_str(&first?)?;
    let matcher = match Matcher::new(&pattern, fold) {
        Ok(matcher) => matcher,
        Err(failed) => return say(&mut answer, &Some(failed)),
    };
    say(&mut answer, &None::<Failed>)?;
    for lines in asked {
        let Lines { lines, most } = serde_json::from_str(&lines?)?;
        let mut found = Hits::default();
        for (number, line) in lines.iter().enumerate() {
            match matcher.find(line) {
                Ok(Some(at)) => found.hits.push((number, line[..at].chars().count())),
                Ok(None) => {}
                Err(TooLong) => found.too_slow += 1,
            }
            if found.hits.len() == most {
                break;
            }
        }
        say(&mut answer, &found)?;
    }
    Ok(())
}

fn say(answer: &mut PipeWriter, what: &impl Serialize) -> io::Result<()> {
    let mut line = serde_json::to_vec(what)?;
    line.push(b'\n');
    answer.write_all(&line)
}
