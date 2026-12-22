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
