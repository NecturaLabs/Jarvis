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
use jarvis_contracts::LIMITS;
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

use super::journal::{Event, Journal};

/// The newest events that are kept here. Older ones are in the run's file.
const KEPT: usize = LIMITS.at("run").at("memory_bytes").whole();
/// How far a page may stay behind before it is let go. It then follows the run again.
const MOST_BEHIND: usize = LIMITS.at("run").at("page_bytes").whole();
const PING: Duration = Duration::from_secs(5);
/// How often it is asked whether the page may still follow.
const CHECK: Duration = Duration::from_secs(1);
/// How much of a run's file is read at once.
const BATCH: usize = 256 * 1024;
/// How long the Python server may say nothing: it sends a ping when nothing happens.
const SILENCE: Duration = Duration::from_secs(3 * PING.as_secs());
const PINGED: &[u8] = b"{\"type\": \"ping\"}\n";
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

/// Takes each event as it is made, until the run is over or no page follows it any more. An empty
/// line says that it is over. An end without one is a broken link, which the pages hear as that, and so
/// is a Python server that hangs and says nothing at all.
async fn take(mut lines: BufReader<UnixStream>, feed: Weak<Feed>, mut gone: oneshot::Receiver<()>) {
    loop {
        let line = tokio::select! {
            _ = &mut gone => return,
            line = timeout(SILENCE, next(&mut lines)) => line.unwrap_or(Ok(None)),
        };
        let Some(feed) = feed.upgrade() else {
            return;
        };
        let mut kept = feed.lock();
        match line {
            Ok(Some(line)) if line == PINGED => {} // each page has its own
            Ok(Some(line)) if line != "\n" => kept.pass(&Event::made(line)),
            ended => {
                kept.is_over = true;
                kept.is_broken = !matches!(ended, Ok(Some(_)));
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
    /// No event comes any more.
    is_over: bool,
    /// The Python server did not say that it is.
    is_broken: bool,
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

/// How the answer to a page ends before its run does.
enum End {
    /// As it should: the page knows that it has all it gets.
    Well,
    /// Cut off: the page knows that something is missing.
    Cut,
}

/// A page's answer: its events go out through `give`, and it is asked whether it may still follow.
struct Reply<M> {
    out: mpsc::Sender<Bytes>,
    may_follow: M,
    checked: Instant,
}

impl<M, F> Reply<M>
where
    M: Fn() -> F,
    F: Future<Output = Option<bool>>,
{
    async fn give(&mut self, line: Bytes) -> Result<(), End> {
        // It is asked once there is room, so that nothing goes out that waited since the answer.
        let room = self.out.reserve().await.map_err(|_| End::Cut)?;
        if self.checked.elapsed() >= CHECK {
            match (self.may_follow)().await {
                Some(true) => self.checked = Instant::now(),
                Some(false) => return Err(End::Well),
                None => return Err(End::Cut),
            }
        }
        room.send(line);
        Ok(())
    }
}

impl Page {
    /// Sends the page all of it on `out`, while `may_follow` says that it still may. An empty piece
    /// ends it well: without one the page knows that something is missing.
    pub async fn send<F>(self, out: mpsc::Sender<Bytes>, may_follow: impl Fn() -> F)
    where
        F: Future<Output = Option<bool>>,
    {
        let mut reply = Reply {
            out,
            may_follow,
            checked: Instant::now(),
        };
        if !matches!(self.pass_on(&mut reply).await, Err(End::Cut)) {
            let _ = reply.out.send(Bytes::new()).await;
        }
    }

    async fn pass_on<M, F>(mut self, reply: &mut Reply<M>) -> Result<(), End>
    where
        M: Fn() -> F,
        F: Future<Output = Option<bool>>,
    {
        reply.give(self.feed.announced()).await?;
        if self.first > self.after.saturating_add(1) {
            self.older(reply).await?;
        }
        for line in std::mem::take(&mut self.missed) {
            reply.give(line).await?;
        }
        loop {
            let event = tokio::select! {
                () = reply.out.closed() => return Err(End::Cut),
                event = timeout(PING, self.events.recv()) => event,
            };
            let line = match event {
                Ok(None) if self.feed.lock().is_broken => return Err(End::Cut),
                Ok(None) => return Ok(()),
                Ok(Some(line)) => {
                    self.behind.fetch_sub(line.len(), Ordering::Relaxed);
                    line
                }
                Err(_) => Bytes::from_static(PINGED),
            };
            reply.give(line).await?;
        }
    }

    /// Sends what is only in the run's file. It is read a batch at a time, so that a page that takes
    /// it slowly holds no thread.
    async fn older<M, F>(&self, reply: &mut Reply<M>) -> Result<(), End>
    where
        M: Fn() -> F,
        F: Future<Output = Option<bool>>,
    {
        let Some(file) = self.feed.run.file.clone() else {
            return Ok(());
        };
        let Ok(mut journal) = spawn_blocking(move || Journal::open(&file))
            .await
            .map_err(|_| End::Cut)?
        else {
            return Ok(());
        };
        let mut sent = self.after;
        loop {
            let batch = move || {
                let mut bytes = 0;
                let mut lines = Vec::new();
                while bytes < BATCH
                    && let Some((seq, line)) = journal.next()
                {
                    bytes += line.len();
                    lines.push((seq, line));
                }
                (journal, lines)
            };
            let (rest, lines) = spawn_blocking(batch).await.map_err(|_| End::Cut)?;
            if lines.is_empty() {
                return Ok(());
            }
            journal = rest;
            for (seq, line) in lines {
                if seq >= self.first {
                    return Ok(());
                }
                if seq > sent {
                    sent = seq;
                    reply.give(line).await?;
                }
            }
        }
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
        let (feed, mut theirs) = followed(started).await;
        theirs.write_all(b"\n").await.unwrap();
        let (out, taken) = mpsc::channel(16);
        feed.follow(0).send(out, || stands(())).await;
        let said = all(taken).await;
        assert!(said.starts_with("{\"type\": \"run\", \"chat\": \"c\", \"title\": \"New\", "));
        assert!(said.ends_with(started));
    }

    #[tokio::test]
    async fn a_page_hears_that_the_link_to_the_python_server_broke() {
        let event = "{\"type\": \"todos\", \"seq\": 1}\n";
        for (sent, ends_well) in [
            (event.to_owned() + "\n", true),
            (event.to_owned(), false),
            (event.to_owned() + "{\"type\": \"to", false),
        ] {
            let (feed, mut theirs) = followed("").await;
            let (out, mut taken) = mpsc::channel(16);
            let page = feed.follow(0);
            theirs.write_all(sent.as_bytes()).await.unwrap();
            drop(theirs);
            page.send(out, || stands(())).await;
            let mut pieces = Vec::new();
            while let Some(piece) = taken.recv().await {
                pieces.push(piece);
            }
            assert_eq!(pieces[1], event);
            assert_eq!(pieces.len(), 2 + usize::from(ends_well));
            assert_eq!(pieces.last().unwrap().is_empty(), ends_well);
            assert!(!feed.goes_on());
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_page_hears_that_the_python_server_hangs() {
        let (feed, mut theirs) = followed("").await;
        let (out, taken) = mpsc::channel(64);
        let page = tokio::spawn(feed.follow(0).send(out, || stands(())));
        for _ in 0..4 {
            tokio::time::sleep(PING).await;
            theirs.write_all(PINGED).await.unwrap();
        }
        tokio::time::sleep(PING).await;
        assert!(
            feed.goes_on(),
            "nothing happens in the run, and that is said"
        );
        tokio::time::sleep(SILENCE).await; // and now nothing is
        page.await.unwrap();
        assert!(!feed.goes_on());
        let said = all(taken).await;
        let pings = said.matches("ping").count();
        assert!((5..=8).contains(&pings), "one for each pause: {pings}");
        assert!(said.ends_with("}\n"));
    }

    #[tokio::test(start_paused = true)]
    async fn a_page_that_may_not_follow_any_more_gets_nothing_that_waited() {
        let (feed, _theirs) = followed("").await;
        feed.lock().keep(&Event::made("{\"seq\": 1}\n".into()));
        feed.lock().keep(&Event::made("{\"seq\": 2}\n".into()));
        let may = Arc::new(std::sync::atomic::AtomicBool::new(true));
        let asked = Arc::clone(&may);
        let (out, mut taken) = mpsc::channel(1);
        let page = tokio::spawn(feed.follow(0).send(out, move || {
            std::future::ready(Some(asked.load(Ordering::Relaxed)))
        }));
        tokio::time::sleep(CHECK).await; // the first waits for the page, and the next for room
        may.store(false, Ordering::Relaxed);
        assert!(
            taken
                .recv()
                .await
                .unwrap()
                .starts_with(b"{\"type\": \"run\"")
        );
        assert_eq!(
            taken.recv().await.unwrap(),
            Bytes::new(),
            "it ends well, without the two"
        );
        page.await.unwrap();
    }

    #[tokio::test]
    async fn a_page_may_name_any_event() {
        let (feed, mut theirs) = followed("{\"seq\": 1}\n").await;
        theirs.write_all(b"\n").await.unwrap();
        let (out, taken) = mpsc::channel(4);
        feed.follow(u64::MAX).send(out, || stands(())).await;
        assert_eq!(all(taken).await.lines().count(), 1);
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
        theirs.write_all(b"\n").await.unwrap();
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
