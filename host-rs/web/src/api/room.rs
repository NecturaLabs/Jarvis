//! Room for the large bodies of requests: they are held whole, so there is only so much of it.

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use bytes::Bytes;
use tokio::{sync::Notify, time::Instant};

use super::{gateway, image::Upload};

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
pub struct Place {
    taken: Option<Taken>,
    /// That the account sends a picture.
    upload: Option<Upload>,
}

struct Taken {
    room: Arc<Room>,
    account: String,
    bytes: usize,
    /// What all bodies together may take for this one to grow.
    in_all: usize,
}

impl Room {
    /// A place for a body, which takes room only as it comes: what it says of its size costs nothing.
    /// `None` when the account has too many under way. The owner has a share that nobody else can fill.
    pub fn enter(self: &Arc<Self>, account: String, is_owner: bool) -> Option<Place> {
        let mut held = self.held();
        let own = held.entry(account.clone()).or_default();
        if own.bodies >= self.most {
            return None;
        }
        own.bodies += 1;
        let taken = Some(Taken {
            room: Arc::clone(self),
            account,
            bytes: 0,
            in_all: self.in_all + if is_owner { self.of_one } else { 0 },
        });
        Some(Place {
            taken,
            upload: None,
        })
    }

    /// As `enter`, once the account has few enough.
    pub async fn wait(self: &Arc<Self>, account: &str, is_owner: bool) -> Place {
        loop {
            let freed = self.freed.notified();
            if let Some(place) = self.enter(account.to_owned(), is_owner) {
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
    /// The place of a picture, which is the only one of its account.
    pub fn with(self, upload: Upload) -> Self {
        Self {
            upload: Some(upload),
            ..self
        }
    }

    /// Takes room for `bytes` more. False when there is not enough: then what it had is free at once,
    /// so that no other body is refused while this one is answered.
    pub fn grow(&mut self, bytes: usize) -> bool {
        let Some(taken) = &mut self.taken else {
            return true;
        };
        let mut held = taken.room.held();
        let in_all: usize = held.values().map(|held| held.bytes).sum();
        let Some(own) = held.get_mut(&taken.account) else {
            return false;
        };
        if own.bytes + bytes > taken.room.of_one || in_all + bytes > taken.in_all {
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
        let taken = self.taken.as_ref();
        taken.map_or_else(String::new, |taken| taken.account.clone())
    }

    /// The body that came, which keeps its place until the last part of it is dropped: an answer
    /// goes on when its client leaves.
    pub fn hold(self, body: Bytes) -> Bytes {
        match self.taken {
            Some(taken) => Bytes::from_owner(Kept(body, taken, self.upload)),
            None => body,
        }
    }
}

struct Kept(
    Bytes,
    #[expect(dead_code, reason = "dropped with the bytes")] Taken,
    #[expect(dead_code, reason = "dropped with the bytes")] Option<Upload>,
);

impl AsRef<[u8]> for Kept {
    fn as_ref(&self) -> &[u8] {
        &self.0
    }
}

/// How long to wait for a body.
pub struct Patience {
    ends: Instant,
    pause: Duration,
}

/// Bytes a second that a slow line still sends.
const SLOWEST: usize = 128 * 1024;
/// What a line may lose beside that.
const SPARE: Duration = Duration::from_secs(15);

impl Patience {
    /// For `whole` from now at most, and `pause` until more of it came.
    pub fn new(whole: Duration, pause: Duration) -> Self {
        Self {
            ends: Instant::now() + whole,
            pause,
        }
    }

    /// For a file or a call of `length` bytes, with `least` for the smallest.
    pub fn for_length(length: usize, least: Duration, pause: Duration) -> Self {
        Self::new(least + time_for(length), pause)
    }

    /// How long to wait for the next piece when `missing` bytes are still to come. Who is almost done
    /// has little time left, so that nobody keeps a place by holding back the end.
    pub fn left(&mut self, missing: usize) -> Duration {
        let now = Instant::now();
        self.ends = self.ends.min(now + SPARE + time_for(missing));
        self.ends.saturating_duration_since(now).min(self.pause)
    }
}

fn time_for(bytes: usize) -> Duration {
    Duration::from_secs((bytes / SLOWEST) as u64)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_place_is_kept_for_as_long_as_any_of_its_body() {
        let Rooms { files, .. } = Rooms::default();
        let enter = |account: &str| files.enter(account.to_owned(), false).unwrap();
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
            .map(|_| files.enter("a".to_owned(), false).unwrap())
            .collect();
        let part = FILES_OF_ONE / 4;
        assert!(bodies.iter_mut().all(|body| body.grow(part)));
        assert!(!bodies[0].grow(1)); // its answer is still to come
        assert!(bodies[1..].iter_mut().all(|body| body.grow(part / 3)));
    }

    #[test]
    fn an_account_has_one_large_call_under_way() {
        let Rooms { calls, .. } = Rooms::default();
        let first = calls.enter("a".to_owned(), false);
        assert!(calls.enter("a".to_owned(), false).is_none());
        assert!(calls.enter("b".to_owned(), false).is_some());
        drop(first);
        assert!(calls.enter("a".to_owned(), false).is_some());
    }

    #[test]
    fn the_owner_finds_room_when_others_have_filled_theirs() {
        let Rooms { files, .. } = Rooms::default();
        let mut others: Vec<_> = ["a", "b", "c"]
            .map(|account| files.enter(account.to_owned(), false).unwrap())
            .into();
        assert!(others.iter_mut().all(|place| place.grow(FILES_OF_ONE)));
        let mut fourth = files.enter("d".to_owned(), false).unwrap();
        let mut owner = files.enter("owner".to_owned(), true).unwrap();
        assert!(!fourth.grow(1));
        assert!(owner.grow(FILES_OF_ONE));
        assert!(!owner.grow(1));
    }

    #[tokio::test(start_paused = true)]
    async fn nobody_keeps_a_place_by_holding_back_the_end() {
        let second = Duration::from_secs(1);
        let length = 64 * 1024 * 1024;
        let mut patience = Patience::for_length(length, 15 * second, 5 * second);
        let began = Instant::now();
        // As slow as a line may be, all of it comes.
        for sent in 0..512 {
            assert!(patience.left(length - sent * SLOWEST) > second);
            tokio::time::sleep(second).await;
        }
        assert_eq!(began.elapsed(), 512 * second);
        // One that sends most of it at once has 15 seconds for the last byte, and no more for each.
        let mut patience = Patience::for_length(length, 15 * second, 5 * second);
        assert_eq!(patience.left(10), 5 * second);
        tokio::time::sleep(12 * second).await;
        assert_eq!(patience.left(5), 3 * second);
        tokio::time::sleep(3 * second).await;
        assert_eq!(patience.left(1), Duration::ZERO);
    }

    #[tokio::test]
    async fn who_waits_for_a_place_gets_it_when_it_is_free() {
        let Rooms { calls, .. } = Rooms::default();
        let first = calls.wait("a", false).await;
        let waits = tokio::spawn(async move { calls.wait("a", false).await });
        tokio::task::yield_now().await;
        assert!(!waits.is_finished());
        drop(first);
        assert!(waits.await.unwrap().grow(CALLS_OF_ONE));
    }
}
