//! How many tokens the model server counts for each one that the engine estimates, by chat.
//!
//! The engine learns it from each answer and says it when a request ends. The next request of the chat
//! begins with it, so that what fits is known before the model has answered. It is kept while the server
//! runs, as the voice keeps its own.

use std::{
    collections::VecDeque,
    path::{Path, PathBuf},
    sync::{Mutex, PoisonError},
};

/// How many chats it is known of, those that were used last.
const MOST: usize = 1000;

struct Known {
    profile: PathBuf,
    session: String,
    ratio: f64,
}

#[derive(Default)]
pub struct Ratios(Mutex<VecDeque<Known>>);

impl Ratios {
    pub fn of(&self, profile: &Path, session: &str) -> Option<f64> {
        let known = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        let it = known
            .iter()
            .find(|it| it.session == session && it.profile == profile)?;
        Some(it.ratio)
    }

    /// A request without a chat of its own has no next one.
    pub fn keep(&self, profile: &Path, session: &str, ratio: f64) {
        if session.is_empty() {
            return;
        }
        let mut known = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        known.retain(|it| it.session != session || it.profile != profile);
        known.push_back(Known {
            profile: profile.to_owned(),
            session: session.to_owned(),
            ratio,
        });
        if known.len() > MOST {
            known.pop_front();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_ratio_is_of_one_chat_and_the_oldest_goes_first() {
        let (ratios, one, other) = (Ratios::default(), Path::new("one"), Path::new("other"));
        ratios.keep(one, "", 3.0);
        assert_eq!(ratios.of(one, ""), None);
        ratios.keep(one, "chat", 1.5);
        ratios.keep(one, "chat", 2.0);
        ratios.keep(other, "chat", 0.8);
        assert_eq!(ratios.of(one, "chat"), Some(2.0));
        assert_eq!(ratios.of(other, "chat"), Some(0.8));
        assert_eq!(ratios.of(one, "another"), None);
        for at in 2..=MOST {
            ratios.keep(other, &at.to_string(), 1.0);
        }
        assert_eq!(ratios.of(one, "chat"), None);
        assert_eq!(ratios.of(other, "chat"), Some(0.8));
    }
}
