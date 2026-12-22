//! How alike a heard name is to a real one, by spelling or by sound.
//!
//! Speech to text writes a name it does not know as words that sound like it. How a name sounds is
//! worked out by the caller's phonemizer and kept here.

use std::{
    collections::HashMap,
    sync::{Mutex, MutexGuard, PoisonError},
};

use crate::{
    Caller,
    names::{self, Item, objs},
};

/// Names whose sound is kept: a library and what was searched for.
const KEPT: usize = 16_384;

#[derive(Default)]
pub struct Heard(Mutex<HashMap<String, String>>);

impl Heard {
    fn known(&self) -> MutexGuard<'_, HashMap<String, String>> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Learns how `names` sound, so that `likeness` can compare them.
    pub async fn learn(&self, caller: &dyn Caller, names: Vec<String>) {
        let mut new: Vec<String> = Vec::new();
        {
            let known = self.known();
            for name in names {
                if !name.is_empty() && !known.contains_key(&name) && !new.contains(&name) {
                    new.push(name);
                }
            }
        }
        if new.is_empty() {
            return;
        }
        let heard = caller.sounds(new.clone()).await;
        let mut known = self.known();
        if known.len() + new.len() > KEPT {
            known.clear();
        }
        known.extend(new.into_iter().zip(heard));
    }

    /// How alike two names are, 0 to 1. A name whose sound was not learnt counts by its spelling.
    pub fn likeness(&self, heard: &str, name: &str) -> f64 {
        let known = self.known();
        let sound = |name: &str| known.get(name).cloned().unwrap_or_default();
        names::similarity(heard, name).max(names::ratio(&sound(heard), &sound(name)))
    }
}

/// Every name an item can be compared by.
pub fn names_of(item: &Item) -> Vec<String> {
    let name = names::text(item, "name").to_owned();
    let artists = objs(item.get("artists")).into_iter();
    let artists = artists.map(|artist| names::text(&artist, "name").to_owned());
    [names::base_title(&name), name]
        .into_iter()
        .chain(artists)
        .collect()
}
