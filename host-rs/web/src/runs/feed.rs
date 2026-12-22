//! One run's events, taken once from the Python server and passed on to the pages that follow it.

use std::{
    collections::VecDeque,
    path::PathBuf,
    sync::{
        Arc, Mutex, MutexGuard, PoisonError, Weak,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};

use anyhow::Context as _;
use bytes::Bytes;
use jarvis_program::pyjson;
use serde::Deserialize;
use serde_json::{Number, json};
use tokio::{
    io::{AsyncBufReadExt as _, AsyncWriteExt as _, BufReader},
    net::UnixStream,
    sync::{mpsc, oneshot},
    task::spawn_blocking,
    time::{Instant, timeout},
};

use super::journal::{self, Event};

/// The newest events that are kept here. Older ones are in the run's file.
const KEPT: usize = 4 * 1024 * 1024;
/// How far a page may stay behind before it is let go. It then follows the run again.
const MOST_BEHIND: usize = 8 * 1024 * 1024;
const PING: Duration = Duration::from_secs(5);
/// How often it is asked whether the page may still follow.
const CHECK: Duration = Duration::from_secs(1);
/// How long the Python server may take to say what runs: it waits for a message on its way.
const LONGEST: Duration = Duration::from_secs(30);

/// What names a run.
#[derive(Deserialize)]
pub struct Run {
    chat: String,
    title: String,
    started_at: Number,
    pub request: String,
    message: String,
    file: Option<PathBuf>,
}

/// What the Python server said first.
pub enum Said {
    Over(Bytes),
    Runs(Line),
}

/// The events of a run that were not asked for yet.
pub struct Line {
    pub run: Run,
    lines: BufReader<UnixStream>,
}

impl Line {
    pub async fn open(socket: UnixStream) -> anyhow::Result<Said> {
        let mut lines = BufReader::new(socket);
        let first = timeout(LONGEST, next(&mut lines)).await??;
        let first = first.context("no answer from the Python server")?;
        if first.starts_with(b"end ") {
            return Ok(Said::Over(first.slice(4..)));
        }
        let run = first.strip_prefix(b"run ").context("an unknown answer")?;
        let run = serde_json::from_slice(run)?;
        Ok(Said::Runs(Self { run, lines }))
    }

    /// Asks for the events and takes those that are in the Python server's memory.
    pub async fn begin(mut self) -> anyhow::Result<Arc<Feed>> {
        self.lines.get_mut().write_all(b"\n").await?;
        let mut kept = Kept {
            title: std::mem::take(&mut self.run.title),
            ..Kept::default()
        };
        loop {
            let line = timeout(LONGEST, next(&mut self.lines)).await??;
            let line = line.context("the events ended too early")?;
            if line == "\n" {
                break;
            }
            kept.keep(&Event::made(line));
        }
        let (left, gone) = oneshot::channel();
        let feed = Arc::new(Feed {
            run: self.run,
            kept: Mutex::new(kept),
            _left: left,
        });
        tokio::spawn(take(self.lines, Arc::downgrade(&feed), gone));
        Ok(feed)
    }
}

/// The next line with its line feed, `None` at the end.
async fn next(lines: &mut BufReader<UnixStream>) -> std::io::Result<Option<Bytes>> {
    let mut line = Vec::new();
    lines.read_until(b'\n', &mut line).await?;
    Ok(line.ends_with(b"\n").then(|| line.into()))
}

/// Takes each event as it is made, until the run is over or no page follows it any more.
async fn take(mut lines: BufReader<UnixStream>, feed: Weak<Feed>, mut gone: oneshot::Receiver<()>) {
    loop {
        let line = tokio::select! {
            _ = &mut gone => return,
            line = next(&mut lines) => line,
        };
        let Some(feed) = feed.upgrade() else {
            return;
        };
        match line {
            Ok(Some(line)) => feed.lock().pass(&Event::made(line)),
            _ => {
                let mut kept = feed.lock();
                kept.is_over = true;
                kept.pages.clear();
                return;
            }
        }
    }
}

/// A run that pages follow.
pub struct Feed {
    run: Run,
    kept: Mutex<Kept>,
    /// Tells `take` that the last page left.
    _left: oneshot::Sender<()>,
}

#[derive(Default)]
struct Kept {
    /// What the chat is called, which an event may change.
    title: String,
    seq: u64,
    events: VecDeque<(u64, Bytes)>,
    bytes: usize,
    pages: Vec<Reader>,
    is_over: bool,
}

/// Where the events for one page go, and how many bytes of them it has not taken yet.
struct Reader {
    events: mpsc::UnboundedSender<Bytes>,
    behind: Arc<AtomicUsize>,
}

impl Kept {
    fn keep(&mut self, event: &Event) {
        if let Some(title) = &event.title {
            self.title.clone_from(title);
        }
        let Some(seq) = event.seq else {
            return;
        };
        self.seq = seq;
        self.bytes += event.line.len();
        self.events.push_back((seq, event.line.clone()));
        while self.bytes > KEPT && self.events.len() > 1 {
            let oldest = self.events.pop_front();
            self.bytes -= oldest.map_or(0, |(_, line)| line.len());
        }
    }

    /// Keeps an event and gives it to every page. One that is too far behind is let go.
    fn pass(&mut self, event: &Event) {
        self.keep(event);
        let length = event.line.len();
        self.pages.retain(|page| {
            page.behind.fetch_add(length, Ordering::Relaxed) + length <= MOST_BEHIND
                && page.events.send(event.line.clone()).is_ok()
        });
    }
}

/// What a page gets of a run: what it missed, then each event as it is made.
pub struct Page {
    feed: Arc<Feed>,
    after: u64,
    /// The first event that is kept in memory: what it missed before that is in the file.
    first: u64,
    missed: Vec<Bytes>,
    events: mpsc::UnboundedReceiver<Bytes>,
    behind: Arc<AtomicUsize>,
}

impl Feed {
    fn lock(&self) -> MutexGuard<'_, Kept> {
        self.kept.lock().unwrap_or_else(PoisonError::into_inner)
    }

    pub fn goes_on(&self) -> bool {
        !self.lock().is_over
    }

    /// The first event a page gets: which request this is.
    fn announced(&self) -> Bytes {
        let run = &self.run;
        let title = self.lock().title.clone();
        let event = json!({
            "type": "run",
            "chat": run.chat,
            "title": title,
            "started_at": run.started_at,
            "request": run.request,
            "message": run.message,
        });
        (pyjson::dumps_letters(&event) + "\n").into()
    }

    /// Follows the run from the event after `after`.
    pub fn follow(self: &Arc<Self>, after: u64) -> Page {
        let (sender, events) = mpsc::unbounded_channel();
        let behind = Arc::default();
        let mut kept = self.lock();
        let missed = kept.events.iter().filter(|(seq, _)| *seq > after);
        let page = Page {
            feed: Arc::clone(self),
            after,
            first: kept.events.front().map_or(kept.seq + 1, |(seq, _)| *seq),
            missed: missed.map(|(_, line)| line.clone()).collect(),
            events,
            behind: Arc::clone(&behind),
        };
        if !kept.is_over {
            kept.pages.push(Reader {
                events: sender,
                behind,
            });
        }
        page
    }
}

impl Page {
    /// Sends the page all of it on `out`, while `may_follow` says that it still may. An empty piece
    /// ends it well: without one the page knows that something is missing.
    pub async fn send<F>(mut self, out: mpsc::Sender<Bytes>, may_follow: impl Fn() -> F)
    where
        F: Future<Output = Option<bool>>,
    {
        let mut checked = Instant::now();
        let _ = self.pass_on(&out, &mut checked, may_follow).await;
    }

    async fn pass_on<F>(
        &mut self,
        out: &mpsc::Sender<Bytes>,
        checked: &mut Instant,
        may_follow: impl Fn() -> F,
    ) -> Option<()>
    where
        F: Future<Output = Option<bool>>,
    {
        out.send(self.feed.announced()).await.ok()?;
        if self.first > self.after + 1
            && let Some(file) = self.feed.run.file.clone()
        {
            let (out, after, first) = (out.clone(), self.after, self.first);
            let older = move || {
                let mut sent = after;
                journal::read(&file, |seq, line| {
                    if seq >= first {
                        return false;
                    }
                    if seq <= sent {
                        return true;
                    }
                    sent = seq;
                    out.blocking_send(line).is_ok()
                });
            };
            spawn_blocking(older).await.ok()?;
        }
        for line in std::mem::take(&mut self.missed) {
            out.send(line).await.ok()?;
        }
        loop {
            let event = tokio::select! {
                () = out.closed() => return None,
                event = timeout(PING, self.events.recv()) => event,
            };
            let line = match event {
                Ok(None) => break,
                Ok(Some(line)) => {
                    self.behind.fetch_sub(line.len(), Ordering::Relaxed);
                    line
                }
                Err(_) => Bytes::from_static(b"{\"type\": \"ping\"}\n"),
            };
            out.send(line).await.ok()?;
            if checked.elapsed() >= CHECK {
                *checked = Instant::now();
                if !may_follow().await? {
                    break;
                }
            }
        }
        out.send(Bytes::new()).await.ok()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    async fn stands(_: ()) -> Option<bool> {
        Some(true)
    }

    /// A run as the Python server tells it, and the end on which it goes on to tell.
    async fn followed(missed: &str) -> (Arc<Feed>, UnixStream) {
        let (ours, mut theirs) = UnixStream::pair().unwrap();
        let run = r#"run {"chat":"c","title":"Old","started_at":1.5,"request":"r","message":"m","file":null}"#;
        let words = format!("{run}\n{missed}\n");
        theirs.write_all(words.as_bytes()).await.unwrap();
        let Said::Runs(line) = Line::open(ours).await.unwrap() else {
            panic!("it runs");
        };
        (line.begin().await.unwrap(), theirs)
    }

    async fn all(mut from: mpsc::Receiver<Bytes>) -> String {
        let mut said = Vec::new();
        while let Some(piece) = from.recv().await {
            said.extend_from_slice(&piece);
        }
        String::from_utf8(said).unwrap()
    }

    #[tokio::test]
    async fn a_page_hears_what_the_chat_is_called_now() {
        let started = "{\"type\": \"started\", \"title\": \"New\", \"seq\": 1}\n";
        let (feed, theirs) = followed(started).await;
        drop(theirs);
        let (out, taken) = mpsc::channel(16);
        feed.follow(0).send(out, || stands(())).await;
        let said = all(taken).await;
        assert!(said.starts_with("{\"type\": \"run\", \"chat\": \"c\", \"title\": \"New\", "));
        assert!(said.ends_with(started));
    }

    #[tokio::test]
    async fn a_page_that_takes_nothing_is_let_go_and_the_others_go_on() {
        let (feed, mut theirs) = followed("").await;
        let slow = feed.follow(0);
        let (out, mut taken) = mpsc::channel(1);
        let quick = tokio::spawn(feed.follow(0).send(out, || stands(())));
        taken.recv().await.unwrap();
        let (each, words) = (1024 * 1024, "x".repeat(1024 * 1024));
        for seq in 1..=10 {
            let line = format!("{{\"type\": \"todos\", \"seq\": {seq}, \"words\": \"{words}\"}}\n");
            theirs.write_all(line.as_bytes()).await.unwrap();
            assert_eq!(taken.recv().await.unwrap(), line);
        }
        assert_eq!(feed.lock().pages.len(), 1);
        assert!(slow.behind.load(Ordering::Relaxed) <= MOST_BEHIND + each + 100);
        assert!(feed.lock().bytes <= KEPT);
        assert_eq!(slow.events.len(), 7); // it still gets these, and then its answer ends
        drop(theirs);
        assert_eq!(taken.recv().await.unwrap(), Bytes::new());
        quick.await.unwrap();
        assert!(!feed.goes_on());
    }

    #[tokio::test]
    async fn the_python_server_hears_that_the_last_page_left() {
        let (feed, mut theirs) = followed("").await;
        let (one, two) = (feed.follow(0), feed.follow(0));
        drop((feed, one));
        theirs.write_all(b"{\"type\": \"audio\"}\n").await.unwrap();
        drop(two);
        let mut asked = Vec::new();
        let ended = tokio::io::AsyncReadExt::read_to_end(&mut theirs, &mut asked);
        let ended = timeout(Duration::from_secs(5), ended).await.unwrap();
        assert!(ended.is_ok() || ended.is_err_and(|error| error.raw_os_error() == Some(104)));
        assert!(asked.is_empty() || asked == b"\n");
    }
}
