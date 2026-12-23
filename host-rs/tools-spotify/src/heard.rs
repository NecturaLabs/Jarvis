//! How alike a heard name is to a real one, by spelling or by sound.
//!
//! Speech to text writes a name it does not know as words that sound like it. How a name sounds is
//! worked out by the caller's phonemizer and kept here.

use std::{
    collections::{HashMap, HashSet},
    sync::{Mutex, MutexGuard, PoisonError},
};

use jarvis_tools_web::alike::ratio;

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
        let names: HashSet<String> = names.into_iter().filter(|name| !name.is_empty()).collect();
        let new: Vec<String> = {
            let known = self.known();
            let unknown = names.iter().filter(|name| !known.contains_key(*name));
            unknown.cloned().collect()
        };
        if new.is_empty() {
            return;
        }
        let heard = caller.sounds(new.clone()).await;
        let mut known = self.known();
        if known.len() + new.len() > KEPT {
            known.retain(|name, _| names.contains(name)); // they are about to be compared
        }
        // One that could not be worked out is asked for again the next time.
        let heard = new.into_iter().zip(heard);
        known.extend(heard.filter_map(|(name, sound)| Some((name, sound?))));
    }

    /// How alike two names are, 0 to 1. A name whose sound was not learnt counts by its spelling.
    pub fn likeness(&self, heard: &str, name: &str) -> f64 {
        let known = self.known();
        let sound = |name: &str| known.get(name).cloned().unwrap_or_default();
        names::similarity(heard, name).max(ratio(&sound(heard), &sound(name)))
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

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicBool, Ordering};

    use jarvis_tools_web::wire::Later;

    use super::*;
    use crate::Memory;

    /// Every name sounds the same, once the phonemizer works.
    #[derive(Default)]
    struct Phonemizer(AtomicBool);

    impl Caller for Phonemizer {
        fn sounds(&self, names: Vec<String>) -> Later<'_, Vec<Option<String>>> {
            let works = self.0.load(Ordering::Relaxed);
            Box::pin(async move { vec![works.then(|| "same".to_owned()); names.len()] })
        }

        fn keep(&self, _: &Memory) -> Later<'_, ()> {
            Box::pin(async {})
        }

        fn may_save(&self) -> Later<'_, bool> {
            Box::pin(async { true })
        }
    }

    fn names(of: impl IntoIterator<Item = &'static str>) -> Vec<String> {
        of.into_iter().map(str::to_owned).collect()
    }

    #[tokio::test]
    async fn a_sound_that_could_not_be_worked_out_is_asked_for_again() {
        let (heard, phonemizer) = (Heard::default(), Phonemizer::default());
        heard.learn(&phonemizer, names(["Phlox", "Daze"])).await;
        assert!(heard.likeness("Phlox", "Daze") < 1.0);
        phonemizer.0.store(true, Ordering::Relaxed);
        heard.learn(&phonemizer, names(["Phlox", "Daze"])).await;
        assert!(heard.likeness("Phlox", "Daze") >= 1.0);
    }

    #[tokio::test]
    async fn names_about_to_be_compared_stay_when_room_is_made() {
        let (heard, phonemizer) = (Heard::default(), Phonemizer(true.into()));
        let many = (0..KEPT - 1).map(|n| n.to_string()).collect();
        heard.learn(&phonemizer, many).await;
        heard.learn(&phonemizer, names(["Phlox"])).await;
        assert_eq!(heard.known().len(), KEPT);
        heard.learn(&phonemizer, names(["Phlox", "Daze"])).await;
        assert_eq!(heard.known().len(), 2);
        assert!(heard.likeness("Phlox", "Daze") >= 1.0);
    }
}
