//! What each computer's user said last, and what its searches listed: `Recent` in `gateway_filter.py`.
//!
//! A look-up comes without the user's words, and whoever sends it may leave out what it is for. The
//! model call before it had them, so they are kept for a few minutes: in memory only, for that one
//! computer, and in no log (ADR 0079).

use std::{
    collections::{HashMap, HashSet},
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use tokio::time::{Instant, sleep};

const KEPT: Duration = Duration::from_secs(300);
/// How often it is looked whether something is too old, also when nobody asks any more.
const TIDIED: Duration = Duration::from_secs(60);
const MOST_LISTED: usize = 200;

/// It has no `Debug`, which would show what was said.
struct Kept {
    until: Instant,
    words: String,
    /// The addresses and posts that allowed searches gave, the newest last.
    listed: Vec<String>,
}

#[derive(Default)]
struct All {
    of: HashMap<String, Kept>,
    is_tidied: bool,
}

#[derive(Clone, Default)]
pub struct Recent(Arc<Mutex<All>>);

impl Recent {
    fn all(&self) -> MutexGuard<'_, All> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Keeps the words of the request that this computer's newest model call is part of.
    pub fn said(&self, computer: &str, words: &str) {
        self.change(computer, |kept| words.clone_into(&mut kept.words));
    }

    /// Keeps what an allowed search listed: to open it is not judged again.
    pub fn lists(&self, computer: &str, addresses: Vec<String>) {
        self.change(computer, |kept| {
            for address in addresses {
                if !kept.listed.contains(&address) {
                    kept.listed.push(address);
                }
            }
            let old = kept.listed.len().saturating_sub(MOST_LISTED);
            kept.listed.drain(..old);
        });
    }

    /// The words and what was listed, both empty when nothing is kept.
    pub fn of(&self, computer: &str) -> (String, HashSet<String>) {
        let mut all = self.all();
        all.forget();
        let kept = all.of.get(computer);
        kept.map_or_else(Default::default, |kept| {
            (kept.words.clone(), kept.listed.iter().cloned().collect())
        })
    }

    fn change(&self, computer: &str, change: impl FnOnce(&mut Kept)) {
        let mut all = self.all();
        all.forget();
        let until = Instant::now() + KEPT;
        let kept = all.of.entry(computer.to_owned()).or_insert_with(|| Kept {
            until,
            words: String::new(),
            listed: Vec::new(),
        });
        kept.until = until;
        change(kept);
        if !std::mem::replace(&mut all.is_tidied, true) {
            tokio::spawn(self.clone().tidy());
        }
    }

    async fn tidy(self) {
        loop {
            sleep(TIDIED).await;
            let mut all = self.all();
            all.forget();
            if all.of.is_empty() {
                all.is_tidied = false;
                return;
            }
        }
    }
}

impl All {
    fn forget(&mut self) {
        let now = Instant::now();
        self.of.retain(|_, kept| kept.until > now);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const PAGE: &str = "https://tides.example/today";

    #[tokio::test(start_paused = true)]
    async fn words_are_forgotten_in_minutes_even_when_nobody_asks() {
        let recent = Recent::default();
        recent.said("one", "When is high water?");
        sleep(KEPT.checked_sub(Duration::from_secs(1)).unwrap()).await;
        recent.lists("two", vec![PAGE.to_owned()]);
        assert_eq!(recent.of("one").0, "When is high water?");
        sleep(Duration::from_secs(2)).await;
        assert_eq!(recent.of("one"), Default::default());
        assert_eq!(recent.of("two"), (String::new(), [PAGE.to_owned()].into()));
        sleep(KEPT + TIDIED).await;
        assert!(recent.all().of.is_empty());
        assert!(!recent.all().is_tidied);
        recent.said("one", "And low water?");
        sleep(KEPT + TIDIED).await;
        assert!(recent.all().of.is_empty());
    }

    #[tokio::test]
    async fn only_the_newest_addresses_are_kept_and_only_for_their_computer() {
        let recent = Recent::default();
        recent.said("one", "When is high water?");
        let some = |from: usize| {
            (from..from + 150)
                .map(|at| format!("{PAGE}/{at}"))
                .collect()
        };
        recent.lists("one", some(0));
        recent.lists("one", some(100));
        let (words, listed) = recent.of("one");
        assert_eq!(words, "When is high water?");
        assert_eq!(listed.len(), MOST_LISTED);
        assert!(!listed.contains(&format!("{PAGE}/49")) && listed.contains(&format!("{PAGE}/50")));
        assert_eq!(recent.of("two"), Default::default());
    }
}
