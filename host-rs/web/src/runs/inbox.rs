//! Words typed into a request while it runs: `webchat/steering.py` in Rust.
//!
//! They can be changed until the worker is sent them. Those that the agent never took are not part of
//! the request, and wait for the next one.

use std::sync::{Mutex, MutexGuard, PoisonError};

use jarvis_contracts::LIMITS;
use serde::Serialize;
use tokio::sync::Notify;

const MOST: usize = LIMITS.at("run").at("steers").whole();

/// Words added to a request.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct Steer {
    pub id: String,
    pub text: String,
}

#[derive(Default)]
struct State {
    steers: Vec<Steer>,
    /// How many of them the worker was sent, and how many the agent took.
    sent: usize,
    taken: usize,
    /// How many of those the request's own file has.
    saved: usize,
    /// The worker takes them.
    is_read: bool,
    is_closed: bool,
}

/// The words added to one request.
#[derive(Default)]
pub struct Inbox {
    state: Mutex<State>,
    changed: Notify,
}

impl Inbox {
    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Returns whether there was room, and the request had not ended.
    pub fn add(&self, steer: Steer) -> bool {
        let mut state = self.lock();
        if state.is_closed || state.steers.len() >= MOST {
            return false;
        }
        state.steers.push(steer);
        drop(state);
        self.changed.notify_waiters();
        true
    }

    /// Changes words that were not sent yet.
    pub fn edit(&self, id: &str, text: &str) -> bool {
        let mut state = self.lock();
        let Some(at) = state.unsent(id) else {
            return false;
        };
        text.clone_into(&mut state.steers[at].text);
        true
    }

    /// Takes back words that were not sent yet, once `keep` has them somewhere else. None when there
    /// are none, which the worker may have by now.
    pub fn claim<E>(
        &self,
        id: &str,
        keep: impl FnOnce(&str) -> Result<(), E>,
    ) -> Option<Result<String, E>> {
        let mut state = self.lock();
        let at = state.unsent(id)?;
        Some(keep(&state.steers[at].text).map(|()| state.steers.remove(at).text))
    }

    /// The worker takes words from now on.
    pub fn read(&self) {
        self.lock().is_read = true;
        self.changed.notify_waiters();
    }

    /// Waits for words that the worker was not sent, which then it was.
    pub async fn next(&self) -> Vec<Steer> {
        loop {
            let changed = self.changed.notified();
            tokio::pin!(changed);
            changed.as_mut().enable(); // a change after the look is heard
            {
                let mut state = self.lock();
                if state.is_read && !state.is_closed && state.sent < state.steers.len() {
                    let fresh = state.steers[state.sent..].to_vec();
                    state.sent = state.steers.len();
                    return fresh;
                }
            }
            changed.await;
        }
    }

    /// The agent took the first `count`. It can only take what was sent, in order.
    pub fn took(&self, count: usize) {
        let mut state = self.lock();
        state.taken = count.clamp(state.taken, state.sent);
    }

    /// The words that the agent took by now.
    pub fn taken_texts(&self) -> Vec<String> {
        let state = self.lock();
        let taken = state.steers[..state.taken].iter();
        taken.map(|steer| steer.text.clone()).collect()
    }

    /// The IDs of the words that the agent took by now.
    pub fn taken(&self) -> Vec<String> {
        let state = self.lock();
        let taken = state.steers[..state.taken].iter();
        taken.map(|steer| steer.id.clone()).collect()
    }

    /// The request's file has what the agent took by now. Returns the IDs of those that are new in it.
    pub fn saved(&self) -> Vec<String> {
        let mut state = self.lock();
        let new = state.saved..state.taken;
        state.saved = state.taken;
        let ids = state.steers[new].iter().map(|steer| steer.id.clone());
        ids.collect()
    }

    /// All words that were added, and those that a request which is cut now does not find again.
    pub fn all_and_unsaved(&self) -> (Vec<String>, Vec<Steer>) {
        let state = self.lock();
        let all = state.steers.iter().map(|steer| steer.id.clone()).collect();
        (all, state.steers[state.saved..].to_vec())
    }

    /// The words that the agent did not take.
    pub fn waiting(&self) -> Vec<Steer> {
        let state = self.lock();
        state.steers[state.taken..].to_vec()
    }

    /// The request ended: no words are added any more.
    pub fn close(&self) {
        self.lock().is_closed = true;
    }
}

impl State {
    /// Where the words with this ID are, unless they were sent.
    fn unsent(&self, id: &str) -> Option<usize> {
        let mut unsent = (self.sent..self.steers.len()).filter(|_| !self.is_closed);
        unsent.find(|at| self.steers[*at].id == id)
    }
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use tokio::time::timeout;

    use super::*;

    fn steer(id: &str, text: &str) -> Steer {
        Steer {
            id: id.to_owned(),
            text: text.to_owned(),
        }
    }

    #[tokio::test(start_paused = true)]
    async fn words_can_be_changed_until_the_worker_has_them() {
        let inbox = Inbox::default();
        assert!(inbox.add(steer("1", "one")) && inbox.add(steer("2", "two")));
        let nothing = timeout(Duration::from_secs(1), inbox.next()).await;
        assert!(nothing.is_err(), "the worker does not read yet");
        assert!(inbox.edit("1", "first"));
        assert_eq!(inbox.claim("2", |_| Err("full")), Some(Err("full")));
        assert_eq!(inbox.waiting().len(), 2, "it stays when nobody else has it");
        let kept = inbox.claim::<()>("2", |_| Ok(()));
        assert_eq!(kept, Some(Ok("two".to_owned())));
        inbox.read();
        assert_eq!(inbox.next().await, [steer("1", "first")]);
        assert!(!inbox.edit("1", "again"));
        assert_eq!(inbox.claim::<()>("1", |_| Ok(())), None);
    }

    #[tokio::test(start_paused = true)]
    async fn words_the_agent_never_took_are_left() {
        let inbox = Inbox::default();
        inbox.read();
        let (sent, ()) = tokio::join!(inbox.next(), async {
            assert!(inbox.add(steer("1", "one")));
        });
        assert_eq!(sent.len(), 1);
        assert!(inbox.add(steer("2", "two")));
        inbox.took(2); // one of them was never sent
        inbox.took(0);
        assert_eq!(inbox.waiting(), [steer("2", "two")]);
        inbox.close();
        assert!(!inbox.add(steer("3", "three")) && !inbox.edit("2", "late"));
        assert!(timeout(Duration::from_secs(1), inbox.next()).await.is_err());
        assert_eq!(inbox.waiting(), [steer("2", "two")]);
    }

    #[test]
    fn a_request_holds_a_few() {
        let inbox = Inbox::default();
        assert!((0..MOST).all(|at| inbox.add(steer(&at.to_string(), "more"))));
        assert!(!inbox.add(steer("last", "more")));
    }
}
