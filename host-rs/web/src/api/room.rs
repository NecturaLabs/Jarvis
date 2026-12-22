//! Room for the large bodies of requests: they are held whole, so there is only so much of it.

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use bytes::Bytes;
use tokio::{sync::Notify, time::Instant};

use super::gateway;

/// The largest body there is, and a few smaller ones beside it.
const FILES_OF_ONE: usize = gateway::LARGEST_BODY + 4 * 1024 * 1024;

/// The largest call, and what a socket has around it.
const CALLS_OF_ONE: usize = gateway::LARGEST_CALL + 4096;

/// Files that are sent have a room of their own, so that they keep no model call waiting.
pub struct Rooms {
    pub files: Arc<Room>,
    pub calls: Arc<Room>,
}

impl Default for Rooms {
    fn default() -> Self {
        let room = |most, of_one, in_all| {
            Arc::new(Room {
                most,
                of_one,
                in_all,
                held: Mutex::default(),
                freed: Notify::new(),
            })
        };
        // Two accounts that fill theirs leave some for a third.
        Self {
            files: room(usize::MAX, FILES_OF_ONE, 3 * FILES_OF_ONE),
            // An account has one call at a time in line.
            calls: room(1, CALLS_OF_ONE, 6 * CALLS_OF_ONE),
        }
    }
}

pub struct Room {
    /// How many bodies of an account may be under way.
    most: usize,
    /// The bytes of one account's bodies, and of all.
    of_one: usize,
    in_all: usize,
    held: Mutex<HashMap<String, Held>>,
    freed: Notify,
}

#[derive(Clone, Copy, Default)]
struct Held {
    bodies: usize,
    bytes: usize,
}

/// Room for one body until this is dropped. A small body needs none.
#[derive(Default)]
#[must_use]
pub struct Place(Option<Taken>);

struct Taken {
    room: Arc<Room>,
    account: String,
    bytes: usize,
}

impl Room {
    /// A place for a body, which takes room only as it comes: what it says of its size costs nothing.
    /// `None` when the account has too many under way.
    pub fn enter(self: &Arc<Self>, account: String) -> Option<Place> {
        let mut held = self.held();
        let own = held.entry(account.clone()).or_default();
        if own.bodies >= self.most {
            return None;
        }
        own.bodies += 1;
        Some(Place(Some(Taken {
            room: Arc::clone(self),
            account,
            bytes: 0,
        })))
    }

    /// As `enter`, once the account has few enough.
    pub async fn wait(self: &Arc<Self>, account: &str) -> Place {
        loop {
            let freed = self.freed.notified();
            if let Some(place) = self.enter(account.to_owned()) {
                return place;
            }
            freed.await;
        }
    }

    fn held(&self) -> MutexGuard<'_, HashMap<String, Held>> {
        self.held.lock().unwrap_or_else(PoisonError::into_inner)
    }
}

impl Drop for Taken {
    fn drop(&mut self) {
        let mut held = self.room.held();
        if let Some(own) = held.get_mut(&self.account) {
            own.bodies -= 1;
            own.bytes -= self.bytes;
            if own.bodies == 0 {
                held.remove(&self.account);
            }
        }
        self.room.freed.notify_waiters();
    }
}

impl Place {
    /// Takes room for `bytes` more. False when there is not enough: then what it had is free at once,
    /// so that no other body is refused while this one is answered.
    pub fn grow(&mut self, bytes: usize) -> bool {
        let Some(taken) = &mut self.0 else {
            return true;
        };
        let mut held = taken.room.held();
        let in_all: usize = held.values().map(|held| held.bytes).sum();
        let Some(own) = held.get_mut(&taken.account) else {
            return false;
        };
        if own.bytes + bytes > taken.room.of_one || in_all + bytes > taken.room.in_all {
            own.bytes -= taken.bytes;
            taken.bytes = 0;
            return false;
        }
        own.bytes += bytes;
        taken.bytes += bytes;
        true
    }

    /// Whose body it is, or "" for a small one.
    pub fn account(&self) -> String {
        let taken = self.0.as_ref();
        taken.map_or_else(String::new, |taken| taken.account.clone())
    }

    /// The body that came, which keeps its place until the last part of it is dropped: an answer
    /// goes on when its client leaves.
    pub fn hold(self, body: Bytes) -> Bytes {
        match self.0 {
            Some(taken) => Bytes::from_owner(Kept(body, taken)),
            None => body,
        }
    }
}

struct Kept(
    Bytes,
    #[expect(dead_code, reason = "dropped with the bytes")] Taken,
);

impl AsRef<[u8]> for Kept {
    fn as_ref(&self) -> &[u8] {
        &self.0
    }
}

/// How long to wait for a body.
#[derive(Clone, Copy)]
pub struct Patience {
    /// Until all of it came.
    pub whole: Duration,
    /// Until more of it came.
    pub pause: Duration,
}

impl Patience {
    /// How long to wait for the next piece of a body that is awaited since `start`.
    pub fn left(&self, start: Instant) -> Duration {
        self.whole.saturating_sub(start.elapsed()).min(self.pause)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_place_is_kept_for_as_long_as_any_of_its_body() {
        let Rooms { files, .. } = Rooms::default();
        let enter = |account: &str| files.enter(account.to_owned()).unwrap();
        let (mut first, mut again) = (enter("a"), enter("a"));
        assert!(first.grow(FILES_OF_ONE));
        assert!(!again.grow(1)); // and nothing of it is taken
        let (mut second, mut third) = (enter("b"), enter("c"));
        assert!(second.grow(FILES_OF_ONE) && third.grow(FILES_OF_ONE - 1));
        let mut fourth = enter("d");
        assert!(!fourth.grow(2) && fourth.grow(1));
        let body = first.hold(Bytes::from_static(b"a body"));
        let part = body.slice(2..);
        drop((body, third));
        assert!(!again.grow(1));
        assert_eq!(part, "body");
        drop(part);
        assert!(again.grow(FILES_OF_ONE));
        drop((again, second, fourth));
        assert!(files.held().is_empty());
        let mut small = Place::default();
        assert!(small.grow(usize::MAX));
        assert_eq!(small.hold(Bytes::from_static(b"x")), "x");
    }

    #[test]
    fn a_body_without_room_leaves_all_of_its_own_to_the_others() {
        let Rooms { files, .. } = Rooms::default();
        let mut bodies: Vec<_> = (0..4)
            .map(|_| files.enter("a".to_owned()).unwrap())
            .collect();
        let part = FILES_OF_ONE / 4;
        assert!(bodies.iter_mut().all(|body| body.grow(part)));
        assert!(!bodies[0].grow(1)); // its answer is still to come
        assert!(bodies[1..].iter_mut().all(|body| body.grow(part / 3)));
    }

    #[test]
    fn an_account_has_one_large_call_under_way() {
        let Rooms { calls, .. } = Rooms::default();
        let first = calls.enter("a".to_owned());
        assert!(calls.enter("a".to_owned()).is_none());
        assert!(calls.enter("b".to_owned()).is_some());
        drop(first);
        assert!(calls.enter("a".to_owned()).is_some());
    }

    #[tokio::test]
    async fn who_waits_for_a_place_gets_it_when_it_is_free() {
        let Rooms { calls, .. } = Rooms::default();
        let first = calls.wait("a").await;
        let waits = tokio::spawn(async move { calls.wait("a").await });
        tokio::task::yield_now().await;
        assert!(!waits.is_finished());
        drop(first);
        assert!(waits.await.unwrap().grow(CALLS_OF_ONE));
    }
}
