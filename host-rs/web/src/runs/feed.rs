//! One run's events, as the pages get them that follow it.

use std::{
    collections::VecDeque,
    path::PathBuf,
    sync::{
        Arc, Mutex, MutexGuard, PoisonError,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};

use bytes::Bytes;
use jarvis_contracts::LIMITS;
use jarvis_program::pyjson;
use serde_json::{Value, json};
use tokio::{
    sync::mpsc,
    task::spawn_blocking,
    time::{Instant, timeout},
};

use super::{journal::Journal, log::Made};

/// The newest events that are kept here. Older ones are in the run's file.
const KEPT: usize = LIMITS.at("run").at("memory_bytes").whole();
/// How far a page may stay behind before it is let go. It then follows the run again.
const MOST_BEHIND: usize = LIMITS.at("run").at("page_bytes").whole();
const PING: Duration = Duration::from_secs(5);
/// How often it is asked whether the page may still follow.
const CHECK: Duration = Duration::from_secs(1);
/// Events on their way to a page, beside those that wait for it: whoever signed out gets no more.
const AT_ONCE: usize = 1;
/// How much of a run's file is read at once.
const BATCH: usize = 256 * 1024;

/// What names a run.
pub struct Named {
    pub chat: String,
    pub title: String,
    pub started_at: f64,
    pub request: String,
    /// What it said, for a page that did not send it.
    pub words: String,
    /// Nobody sent it: a command beside the chat began it.
    pub is_woken: bool,
    /// Where its events are kept.
    pub file: Option<PathBuf>,
}

/// A run that pages follow.
pub struct Feed {
    run: Named,
    kept: Mutex<Kept>,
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
}

/// Where the events for one page go, and how many bytes of them it has not taken yet.
struct Reader {
    events: mpsc::UnboundedSender<Bytes>,
    behind: Arc<AtomicUsize>,
}

impl Kept {
    fn keep(&mut self, seq: u64, line: Bytes) {
        self.seq = seq;
        self.bytes += line.len();
        self.events.push_back((seq, line));
        while self.bytes > KEPT && self.events.len() > 1 {
            let oldest = self.events.pop_front();
            self.bytes -= oldest.map_or(0, |(_, line)| line.len());
        }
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

    pub fn new(mut run: Named) -> Arc<Self> {
        let kept = Kept {
            title: std::mem::take(&mut run.title),
            ..Kept::default()
        };
        Arc::new(Self {
            run,
            kept: Mutex::new(kept),
        })
    }

    /// Takes back an event from before a restart.
    pub fn keep(&self, seq: u64, line: Bytes) {
        self.lock().keep(seq, line);
    }

    /// Keeps an event and gives it to every page. One that is too far behind is let go.
    pub fn pass(&self, made: &Made) {
        let mut kept = self.lock();
        if let Some(seq) = made.seq {
            kept.keep(seq, made.line.clone());
        }
        let length = made.line.len();
        kept.pages.retain(|page| {
            page.behind.fetch_add(length, Ordering::Relaxed) + length <= MOST_BEHIND
                && page.events.send(made.line.clone()).is_ok()
        });
    }

    /// No event comes any more: each page ends once it has what there is.
    pub fn end(&self) {
        let mut kept = self.lock();
        kept.is_over = true;
        kept.pages.clear();
    }

    pub fn title(&self) -> String {
        self.lock().title.clone()
    }

    pub fn words(&self) -> &str {
        &self.run.words
    }

    pub fn call(&self, title: &str) {
        title.clone_into(&mut self.lock().title);
    }

    /// What the run is, for a page that was closed to follow it again.
    pub fn info(&self) -> Value {
        let (run, kept) = (&self.run, self.lock());
        let mut info = json!({
            "started_at": run.started_at,
            "seq": kept.seq,
            "request": run.request,
            "message": run.words,
            "chat": run.chat,
            "title": kept.title,
        });
        if run.is_woken {
            info["woken"] = true.into();
        }
        info
    }

    /// The first event a page gets, unless it sent the request: which one this is.
    fn announced(&self) -> Bytes {
        let run = &self.run;
        let title = self.lock().title.clone();
        let mut event = json!({
            "type": "run",
            "chat": run.chat,
            "title": title,
            "started_at": run.started_at,
            "request": run.request,
            "message": run.words,
        });
        if run.is_woken {
            event["woken"] = true.into();
        }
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
    /// When that was asked last. Nothing goes out before the first time.
    checked: Option<Instant>,
}

impl<M, F> Reply<M>
where
    M: Fn() -> F,
    F: Future<Output = Option<bool>>,
{
    async fn give(&mut self, line: Bytes) -> Result<(), End> {
        // It is asked once there is room, so that nothing goes out that waited since the answer.
        let room = self.out.reserve().await.map_err(|_| End::Cut)?;
        if self.checked.is_none_or(|at| at.elapsed() >= CHECK) {
            match (self.may_follow)().await {
                Some(true) => self.checked = Some(Instant::now()),
                Some(false) => return Err(End::Well),
                None => return Err(End::Cut),
            }
        }
        room.send(line);
        Ok(())
    }
}

impl Page {
    /// The page's answer, made while it is taken, as long as `may_follow` says that it still may. It
    /// `is_told` first which request this is, unless it sent that. An empty piece ends it well: without
    /// one the page knows that something is missing. `place` is let go at the end.
    pub fn stream<F>(
        self,
        is_told: bool,
        may_follow: impl Fn() -> F + Send + Sync + 'static,
        place: impl Send + 'static,
    ) -> mpsc::Receiver<Bytes>
    where
        F: Future<Output = Option<bool>> + Send,
    {
        let (out, taken) = mpsc::channel(AT_ONCE);
        tokio::spawn(async move {
            let _place = place;
            self.send(out, is_told, may_follow).await;
        });
        taken
    }

    async fn send<F>(self, out: mpsc::Sender<Bytes>, is_told: bool, may_follow: impl Fn() -> F)
    where
        F: Future<Output = Option<bool>>,
    {
        let mut reply = Reply {
            out,
            may_follow,
            checked: None,
        };
        if !matches!(self.pass_on(&mut reply, is_told).await, Err(End::Cut)) {
            let _ = reply.out.send(Bytes::new()).await;
        }
    }

    async fn pass_on<M, F>(mut self, reply: &mut Reply<M>, is_told: bool) -> Result<(), End>
    where
        M: Fn() -> F,
        F: Future<Output = Option<bool>>,
    {
        if is_told {
            reply.give(self.feed.announced()).await?;
        }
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
                Ok(None) => return Ok(()),
                Ok(Some(line)) => {
                    self.behind.fetch_sub(line.len(), Ordering::Relaxed);
                    line
                }
                Err(_) => Bytes::from_static(b"{\"type\": \"ping\"}\n"),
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

    fn feed() -> Arc<Feed> {
        Feed::new(Named {
            chat: "c".to_owned(),
            title: "Old".to_owned(),
            started_at: 1.5,
            request: "r".to_owned(),
            words: "m".to_owned(),
            is_woken: false,
            file: None,
        })
    }

    fn made(seq: u64, words: &str) -> Made {
        let line = format!("{{\"type\": \"todos\", \"seq\": {seq}, \"words\": \"{words}\"}}\n");
        Made {
            seq: Some(seq),
            line: line.into(),
        }
    }

    async fn all(mut from: mpsc::Receiver<Bytes>) -> String {
        let mut said = Vec::new();
        while let Some(piece) = from.recv().await {
            said.extend_from_slice(&piece);
        }
        String::from_utf8(said).unwrap()
    }

    #[tokio::test]
    async fn a_page_hears_what_the_chat_is_called_now_and_then_what_it_missed() {
        let feed = feed();
        feed.pass(&made(1, "one"));
        feed.call("New");
        feed.pass(&made(2, "two"));
        feed.end();
        for (is_told, after) in [(true, 0), (false, 1)] {
            let (out, taken) = mpsc::channel(16);
            feed.follow(after).send(out, is_told, || stands(())).await;
            let said = all(taken).await;
            let first = "{\"type\": \"run\", \"chat\": \"c\", \"title\": \"New\", ";
            assert_eq!(said.starts_with(first), is_told);
            assert_eq!(said.contains("one"), after == 0);
            assert!(said.ends_with("\"two\"}\n"));
        }
        assert_eq!(feed.info()["seq"], 2);
    }

    #[tokio::test(start_paused = true)]
    async fn a_page_that_may_not_follow_any_more_gets_nothing_that_waited() {
        let feed = feed();
        feed.pass(&made(1, "one"));
        feed.pass(&made(2, "two"));
        let may = Arc::new(std::sync::atomic::AtomicBool::new(true));
        let asked = Arc::clone(&may);
        let may_follow = move || std::future::ready(Some(asked.load(Ordering::Relaxed)));
        let mut taken = feed.follow(0).stream(true, may_follow, ());
        tokio::time::sleep(CHECK).await; // the first waits for the page, and the next for room
        may.store(false, Ordering::Relaxed);
        let first = taken.recv().await.unwrap();
        assert!(first.starts_with(b"{\"type\": \"run\""));
        let last = taken.recv().await.unwrap();
        assert_eq!(last, Bytes::new(), "it ends well, without the two");
        assert!(taken.recv().await.is_none());
    }

    #[tokio::test]
    async fn a_page_whose_session_is_over_by_then_gets_nothing_at_all() {
        let feed = feed();
        feed.pass(&made(1, "one"));
        feed.end();
        for (may_follow, end) in [(Some(false), Some(Bytes::new())), (None, None)] {
            let may_follow = move || std::future::ready(may_follow);
            let mut taken = feed.follow(0).stream(true, may_follow, ());
            assert_eq!(taken.recv().await, end);
            assert!(taken.recv().await.is_none());
        }
    }

    #[tokio::test]
    async fn a_page_may_name_any_event() {
        let feed = feed();
        feed.pass(&made(1, "one"));
        feed.end();
        let (out, taken) = mpsc::channel(4);
        let page = tokio::spawn(feed.follow(u64::MAX).send(out, true, || stands(())));
        assert_eq!(all(taken).await.lines().count(), 1);
        page.await.unwrap();
    }

    #[tokio::test]
    async fn a_page_that_takes_nothing_is_let_go_and_the_others_go_on() {
        let feed = feed();
        let slow = feed.follow(0);
        let (out, mut taken) = mpsc::channel(1);
        let quick = tokio::spawn(feed.follow(0).send(out, true, || stands(())));
        taken.recv().await.unwrap();
        let (each, words) = (1024 * 1024, "x".repeat(1024 * 1024));
        for seq in 1..=10 {
            let made = made(seq, &words);
            feed.pass(&made);
            assert_eq!(taken.recv().await.unwrap(), made.line);
        }
        assert_eq!(feed.lock().pages.len(), 1);
        assert!(slow.behind.load(Ordering::Relaxed) <= MOST_BEHIND + each + 100);
        assert!(feed.lock().bytes <= KEPT);
        assert_eq!(slow.events.len(), 7); // it still gets these, and then its answer ends
        feed.end();
        assert_eq!(taken.recv().await.unwrap(), Bytes::new());
        quick.await.unwrap();
    }
}
