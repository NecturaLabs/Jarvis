//! What Jarvis does with videos: it downloads one, or its sound, and watches one for the model.
//!
//! [`Media::download`] and [`Media::watch`] do one call each. Who may ask, which addresses and files
//! are allowed, how speech becomes text and how a picture is prepared for the model are the caller's
//! ([`Caller`]). Everything that opens a video runs in a sandbox, and nothing here plays one.

pub mod bridge;
mod download;
pub mod facts;
mod log;
mod sandbox;
pub mod video;
pub mod watch;
pub mod ytdlp;

use std::{
    path::{Path, PathBuf},
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
};

use jarvis_system::scope::Runner;
use jarvis_tools_web::wire::{Later, Wire};
use serde::Serialize;
use tokio::sync::{OwnedRwLockReadGuard, RwLock, Semaphore};

pub use crate::{
    download::Download,
    facts::FACTS,
    watch::{Seen, Source, Watch},
};

pub struct Media {
    wire: Arc<dyn Wire>,
    networks: Arc<Path>,
    runner: Arc<dyn Runner>,
    /// The program that has [`bridge::run`] as its `bridge` command.
    program: Arc<Path>,
    downloading: Arc<Semaphore>,
    /// Held for reading by whatever is not over yet.
    working: Arc<RwLock<()>>,
}

/// Why a call has no answer.
#[derive(Debug, PartialEq, Eq)]
pub enum Failed {
    /// In words for the model.
    Said(String),
    Stopped(String),
    /// Something on this computer that no words are for.
    Inside(std::io::ErrorKind),
}

impl From<std::io::Error> for Failed {
    fn from(error: std::io::Error) -> Self {
        Self::Inside(error.kind())
    }
}

/// A part of the sound of a video, in samples of 16 bits, `sound_hz` a second.
#[derive(Clone, Copy, Debug, Serialize)]
pub struct Piece<'a> {
    pub file: &'a Path,
    pub first: usize,
    pub end: usize,
    /// Seconds that making text of it may take.
    pub limit: f64,
}

/// What a call needs of the one who made it.
pub trait Caller: Sync {
    /// A download has begun. How it ended is the call's answer, much later.
    fn started(&self, text: &str, note: &str);
    /// What is said in a piece of sound, or none when that could not be found out.
    fn hear<'a>(&'a self, piece: Piece<'a>) -> Later<'a, Option<String>>;
    /// Shows the model a picture, and says whether it is one.
    fn show<'a>(&'a self, name: &'a str, file: &'a Path) -> Later<'a, bool>;
}

impl Media {
    /// Reaches the network through `wire`, reads this PC's own networks from `networks` and starts
    /// programs with `runner`.
    pub fn new(
        wire: Arc<dyn Wire>,
        networks: impl Into<PathBuf>,
        runner: Arc<dyn Runner>,
        program: impl Into<PathBuf>,
    ) -> Self {
        Self {
            wire,
            networks: networks.into().into(),
            runner,
            program: program.into().into(),
            downloading: Arc::new(Semaphore::new(1)),
            working: Arc::default(),
        }
    }

    /// Waits until nothing runs any more and every private folder is gone. The calls must have ended
    /// or been stopped before.
    pub async fn finish(&self) {
        drop(self.working.write().await);
    }

    async fn work(&self) -> OwnedRwLockReadGuard<()> {
        self.working.clone().read_owned().await
    }

    /// A name for a scope that no other has, also not one of another `Media` in this process.
    fn unit(what: &str) -> String {
        static UNITS: AtomicU64 = AtomicU64::new(0);
        let number = UNITS.fetch_add(1, Ordering::Relaxed);
        let since = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH);
        let since = since.map_or(0, |since| since.as_millis());
        format!("jarvis-{what}-{}-{since}-{number}", std::process::id())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The end of one scope would be the end of its namesake.
    #[test]
    fn no_two_scopes_have_one_name() {
        let names: std::collections::HashSet<_> = (0..1000).map(|_| Media::unit("test")).collect();
        assert_eq!(names.len(), 1000);
    }
}
