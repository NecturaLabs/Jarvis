//! What each account may have under way at once. More would let one take every request's place.

use std::{
    collections::HashMap,
    sync::{Mutex, MutexGuard, PoisonError},
};

/// Of each kind.
const MOST: usize = 3;

/// What takes a place of an account. A disconnect must not wait for a call to end.
#[derive(Clone, Copy, PartialEq, Eq, Hash)]
pub enum Kind {
    Spotify,
    SpotifyDisconnect,
    Speech,
}

#[derive(Default)]
pub struct Places(Mutex<HashMap<(String, Kind), usize>>);

/// One of an account's places, free again when this is dropped.
pub struct Place<'a> {
    all: &'a Places,
    of: (String, Kind),
}

impl Places {
    fn taken(&self) -> MutexGuard<'_, HashMap<(String, Kind), usize>> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// A place for one more of an account's `kind`, if it has one left.
    pub fn take(&self, profile: &str, kind: Kind) -> Option<Place<'_>> {
        let of = (profile.to_owned(), kind);
        let mut taken = self.taken();
        let count = taken.entry(of.clone()).or_default();
        (*count < MOST).then(|| {
            *count += 1;
            Place { all: self, of }
        })
    }
}

impl Drop for Place<'_> {
    fn drop(&mut self) {
        let mut taken = self.all.taken();
        if let Some(count) = taken.get_mut(&self.of) {
            *count -= 1;
            if *count == 0 {
                taken.remove(&self.of);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_account_has_three_places_of_each_kind_and_gets_them_back() {
        let places = Places::default();
        let mut held: Vec<_> = (0..MOST)
            .map(|_| places.take("one", Kind::Speech))
            .collect();
        assert!(held.iter().all(Option::is_some));
        assert!(places.take("one", Kind::Speech).is_none());
        assert!(places.take("one", Kind::Spotify).is_some());
        assert!(places.take("another", Kind::Speech).is_some());
        held.pop();
        assert!(places.take("one", Kind::Speech).is_some());
        held.clear();
        assert!(places.taken().is_empty());
    }
}
