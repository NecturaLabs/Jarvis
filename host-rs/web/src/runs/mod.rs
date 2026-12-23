//! The requests that run, as pages follow them: `webchat/runs.py` in Rust, for what is told of them.
//!
//! The Python server still makes the events. This program takes them once for each run, keeps the
//! newest and passes them on to every page, so that a page costs no thread there.

mod feed;
mod journal;
// These are used once the start of a request is here.
#[cfg(test)]
mod files;
#[cfg(test)]
mod inbox;
#[cfg(test)]
mod line;
#[cfg(test)]
mod log;
#[cfg(test)]
mod queue;
#[cfg(test)]
mod turn;

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, PoisonError, Weak},
};

use bytes::Bytes;
use tokio::sync::Mutex as Turn;

use crate::link::{Link, Question};

pub use feed::Feed;

/// What a page finds that asks for a request.
pub enum Found {
    /// It is over, and this one event says how.
    Over(Bytes),
    Runs(Arc<Feed>),
}

/// The feed of a run, if a page follows it. Whoever begins one keeps the others waiting.
type Slot = Arc<Turn<Weak<Feed>>>;

/// The runs that pages follow, by account and request.
#[derive(Default)]
pub struct Runs(Mutex<HashMap<(String, String), Slot>>);

impl Runs {
    /// The run of an account's chat, or of one request in it, or what became of that.
    pub async fn find(
        &self,
        link: &Link,
        profile: &str,
        chat: &str,
        request: Option<&str>,
    ) -> anyhow::Result<Found> {
        let question = Question::Follow {
            profile,
            chat,
            request,
        };
        let line = match feed::Line::open(link.follow(question).await?).await? {
            feed::Said::Over(event) => return Ok(Found::Over(event)),
            feed::Said::Runs(line) => line,
        };
        let slot = self.slot((profile.to_owned(), line.run.request.clone()));
        let mut kept = slot.lock().await;
        if let Some(feed) = kept.upgrade().filter(|feed| feed.goes_on()) {
            return Ok(Found::Runs(feed)); // its events come already
        }
        let feed = line.begin().await?;
        *kept = Arc::downgrade(&feed);
        Ok(Found::Runs(feed))
    }

    fn slot(&self, key: (String, String)) -> Slot {
        let mut slots = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        slots.retain(|_, slot| {
            let is_followed = |feed: &Weak<Feed>| feed.strong_count() > 0;
            slot.try_lock().is_ok_and(|feed| is_followed(&feed)) || Arc::strong_count(slot) > 1
        });
        Arc::clone(slots.entry(key).or_default())
    }
}

#[cfg(test)]
mod tests {
    use tokio::{
        io::{AsyncReadExt as _, AsyncWriteExt as _},
        net::UnixStream,
        sync::mpsc,
    };

    use super::*;

    /// Follows the one request ID that every account of these tests has, and plays the Python server,
    /// which names a run of `profile`. Says whether its events were asked for, too.
    async fn follow(runs: &Runs, profile: &str) -> (Arc<Feed>, Option<UnixStream>) {
        let (link, python) = Link::pair();
        let answers = async {
            let (asked, mut socket) = python.asked().await;
            assert_eq!(asked["profile"], profile);
            let run = format!(
                "run {{\"chat\":\"c\",\"title\":\"{profile}\",\"started_at\":1,\"request\":\"r\",\"message\":\"\",\"file\":null}}\n"
            );
            socket.write_all(run.as_bytes()).await.unwrap();
            if socket.read(&mut [0]).await.unwrap() == 0 {
                return None;
            }
            socket.write_all(b"\n").await.unwrap();
            Some(socket)
        };
        let (found, socket) = tokio::join!(runs.find(&link, profile, "c", None), answers);
        match found.unwrap() {
            Found::Runs(feed) => (feed, socket),
            Found::Over(_) => panic!("it runs"),
        }
    }

    async fn heard(feed: &Arc<Feed>) -> String {
        let (out, mut taken) = mpsc::channel(8);
        let page = feed.follow(0);
        tokio::spawn(page.send(out, || std::future::ready(Some(true))));
        let mut said = Vec::new();
        while let Some(piece) = taken.recv().await {
            said.extend_from_slice(&piece);
        }
        String::from_utf8(said).unwrap()
    }

    #[tokio::test]
    async fn two_accounts_with_the_same_request_have_a_run_each() {
        let runs = Runs::default();
        let (one, first) = follow(&runs, "one").await;
        let (two, second) = follow(&runs, "two").await;
        assert!(!Arc::ptr_eq(&one, &two));
        for (feed, socket, own) in [(one, first, "one"), (two, second, "two")] {
            let event = format!("{{\"seq\": 1, \"of\": \"{own}\"}}\n\n");
            let mut socket = socket.expect("each one's events are asked for");
            socket.write_all(event.as_bytes()).await.unwrap();
            let said = heard(&feed).await;
            assert!(said.contains(&format!("\"title\": \"{own}\"")));
            assert!(said.contains(&event[..event.len() - 1]));
        }
    }

    #[tokio::test]
    async fn a_run_is_asked_for_again_once_its_feed_broke() {
        let runs = Runs::default();
        let (feed, socket) = follow(&runs, "one").await;
        let (same, asked) = follow(&runs, "one").await;
        assert!(Arc::ptr_eq(&feed, &same) && asked.is_none());
        drop(socket); // a slow page may still have what came before
        while feed.goes_on() {
            tokio::task::yield_now().await;
        }
        let (again, asked) = follow(&runs, "one").await;
        assert!(!Arc::ptr_eq(&feed, &again) && asked.is_some());
        assert!(again.goes_on());
    }
}
