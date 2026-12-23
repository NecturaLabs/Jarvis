//! What each account may have the speech models do at once, and all accounts together.

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
};

/// What takes a place. An account has one of each.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Kind {
    Speak,
    Hear,
    Sample,
    Listen,
    Wake,
}

impl Kind {
    /// Over all accounts.
    const fn most(self) -> usize {
        match self {
            Self::Listen => 8,
            Self::Wake => 16,
            Self::Speak | Self::Hear | Self::Sample => usize::MAX,
        }
    }
}

/// Of each kind that was given up and still goes on, over all accounts.
const MOST_LEFT: usize = 4;

/// Whose place it is, and whether nobody waits for its work any more.
type Taken = HashMap<(Kind, String), bool>;

#[derive(Clone, Default)]
pub struct Places(Arc<Mutex<Taken>>);

/// A place, free again when this is dropped.
#[derive(Debug)]
pub struct Place {
    all: Arc<Mutex<Taken>>,
    of: (Kind, String),
}

fn lock(all: &Mutex<Taken>) -> MutexGuard<'_, Taken> {
    all.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Places {
    /// The account's place for `kind`, if that is free and not too many others have theirs.
    pub fn take(&self, kind: Kind, account: &str) -> Option<Place> {
        let of = (kind, account.to_owned());
        let mut taken = lock(&self.0);
        let same = || taken.iter().filter(|((other, _), _)| *other == kind);
        let left = same().filter(|(_, is_left)| **is_left).count();
        if taken.contains_key(&of) || same().count() >= kind.most() || left >= MOST_LEFT {
            return None;
        }
        taken.insert(of.clone(), false);
        Some(Place {
            all: Arc::clone(&self.0),
            of,
        })
    }
}

impl Place {
    /// Counts its work as left behind.
    pub fn leave(&self) {
        lock(&self.all).insert(self.of.clone(), true);
    }
}

impl Drop for Place {
    fn drop(&mut self) {
        lock(&self.all).remove(&self.of);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_account_has_one_place_of_each_kind_and_all_together_only_some() {
        let places = Places::default();
        let mine = places.take(Kind::Listen, "one").unwrap();
        assert!(places.take(Kind::Listen, "one").is_none());
        assert!(places.take(Kind::Wake, "one").is_some());
        let others: Vec<_> = (1..Kind::Listen.most())
            .map(|number| places.take(Kind::Listen, &number.to_string()).unwrap())
            .collect();
        assert!(places.take(Kind::Listen, "late").is_none());
        drop(mine);
        assert!(places.take(Kind::Listen, "late").is_some());
        drop(others);
        assert!(lock(&places.0).is_empty());
    }

    #[test]
    fn only_a_few_of_all_accounts_are_left_behind() {
        let places = Places::default();
        let left: Vec<_> = (0..MOST_LEFT)
            .map(|number| places.take(Kind::Speak, &number.to_string()).unwrap())
            .collect();
        assert!(places.take(Kind::Speak, "one more").is_some());
        for place in &left {
            place.leave();
        }
        assert!(places.take(Kind::Speak, "one more").is_none());
        assert!(places.take(Kind::Hear, "one more").is_some());
        drop(left);
        assert!(places.take(Kind::Speak, "one more").is_some());
    }
}
