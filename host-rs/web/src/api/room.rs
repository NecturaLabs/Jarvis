//! Room for the large bodies of requests: they are held whole, so there is only so much of it.

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use bytes::Bytes;
use tokio::time::Instant;

use super::gateway;

/// What one account may have held at once, from the page and its computers: the largest body there
/// is, and a few smaller ones beside it.
const OF_ONE: usize = gateway::LARGEST_BODY + 4 * 1024 * 1024;
const IN_ALL: usize = 2 * OF_ONE;

/// The bytes each account has room for now.
#[derive(Default)]
pub struct Room(Mutex<HashMap<String, usize>>);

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
    /// Room for a body of `bytes`, `None` when there is not enough now.
    pub fn take(self: &Arc<Self>, account: String, bytes: usize) -> Option<Place> {
        let mut held = self.held();
        let own = held.get(&account).copied().unwrap_or_default();
        if own + bytes > OF_ONE || held.values().sum::<usize>() + bytes > IN_ALL {
            return None;
        }
        held.insert(account.clone(), own + bytes);
        let room = Arc::clone(self);
        Some(Place(Some(Taken {
            room,
            account,
            bytes,
        })))
    }

    fn held(&self) -> MutexGuard<'_, HashMap<String, usize>> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }
}

impl Drop for Taken {
    fn drop(&mut self) {
        let mut held = self.room.held();
        if let Some(own) = held.get_mut(&self.account) {
            *own -= self.bytes;
            if *own == 0 {
                held.remove(&self.account);
            }
        }
    }
}

impl Place {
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
        let room = Arc::new(Room::default());
        let take = |account: &str, bytes| room.take(account.to_owned(), bytes);
        let first = take("a", OF_ONE).unwrap();
        assert!(take("a", 1).is_none());
        let second = take("b", OF_ONE - 1).unwrap();
        assert!(take("c", 2).is_none());
        let third = take("c", 1).unwrap();
        let body = first.hold(Bytes::from_static(b"a body"));
        let part = body.slice(2..);
        drop(body);
        assert!(take("a", 1).is_none());
        assert_eq!(part, "body");
        drop(part);
        drop(take("a", OF_ONE).unwrap());
        drop((second, third));
        assert!(room.held().is_empty());
        assert_eq!(Place::default().hold(Bytes::from_static(b"x")), "x");
    }
}
