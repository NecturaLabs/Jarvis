//! What each account may have under way at once. More would let one take every request's place.

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
};

/// Of each kind.
const MOST: usize = 3;
/// Pages that follow a request. A person with many tabs has a few on each device.
const MOST_PAGES: usize = 24;
/// Look-ups. A client begins four side by side, and one account must not take the places of all.
const MOST_LOOK_UPS: usize = 6;

/// What takes a place of an account. A disconnect must not wait for a call to end.
#[derive(Clone, Copy, PartialEq, Eq, Hash)]
pub enum Kind {
    Spotify,
    SpotifyDisconnect,
    Speech,
    /// The page has its own, so that a computer that is spoken to does not keep it silent.
    SpeechOfPage,
    Page,
    /// Look-ups of an account's computers. All accounts share a few more.
    LookUp,
}

#[derive(Clone, Default)]
pub struct Places(Arc<Mutex<HashMap<(String, Kind), usize>>>);

/// One of an account's places, free again when this is dropped.
pub struct Place {
    all: Places,
    of: (String, Kind),
}

impl Places {
    fn taken(&self) -> MutexGuard<'_, HashMap<(String, Kind), usize>> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// A place for one more of an account's `kind`, if it has one left.
    pub fn take(&self, profile: &str, kind: Kind) -> Option<Place> {
        let of = (profile.to_owned(), kind);
        let mut taken = self.taken();
        let count = taken.entry(of.clone()).or_default();
        let most = match kind {
            Kind::Page => MOST_PAGES,
            Kind::LookUp => MOST_LOOK_UPS,
            _ => MOST,
        };
        (*count < most).then(|| {
            *count += 1;
            Place {
                all: self.clone(),
                of,
            }
        })
    }
}

impl Drop for Place {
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
        let pages: Vec<_> = (0..MOST_PAGES)
            .map(|_| places.take("one", Kind::Page))
            .collect();
        assert!(pages.iter().all(Option::is_some));
        assert!(places.take("one", Kind::Page).is_none());
        assert!(places.take("another", Kind::Page).is_some());
        drop(pages);
        held.pop();
        assert!(places.take("one", Kind::Speech).is_some());
        held.clear();
        assert!(places.taken().is_empty());
    }
}
