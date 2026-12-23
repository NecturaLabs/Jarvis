//! What the one who asks for the jobs knows of them besides the file.
//!
//! This program keeps nothing between two calls. So it can end at any time, and Python can go on from what
//! the last call made of this.

use serde::{Deserialize, Serialize};

use crate::job::Job;

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Memory {
    /// Nobody looked for due jobs yet. Only the voice service does, and one that is started again beside it
    /// has the same memory.
    pub first: bool,
    /// An answer that may have had due jobs is missing.
    pub unheard: bool,
    /// The wall clock less the steady one, at the last look.
    pub apart: Option<f64>,
    /// A damaged file was set aside, and the new one does not say so yet.
    pub lost: bool,
    /// The file whose damaged entries have a copy: its number and its time.
    pub copied: Option<(u64, i128)>,
    /// What an earlier service began and never ended, until it was told of.
    pub left: Vec<Job>,
    /// What was told of and not done, though the file could not be told so. The next write notes it.
    pub unnoted: Vec<Job>,
    /// Up to when, by the steady clock, the times of each listed job were dealt with.
    pub looked_at: Vec<(Job, f64)>,
}

impl Default for Memory {
    fn default() -> Self {
        Self {
            first: true,
            unheard: false,
            apart: None,
            lost: false,
            copied: None,
            left: Vec::new(),
            unnoted: Vec::new(),
            looked_at: Vec::new(),
        }
    }
}

impl Memory {
    /// Whether an earlier service began the job with that number, and nobody told of it yet.
    pub(crate) fn is_left(&self, id: i64) -> bool {
        self.left.iter().any(|job| job.id == id)
    }

    /// When the times of a job were last dealt with, by the steady clock.
    pub(crate) fn looked_at(&self, job: &Job) -> Option<f64> {
        let mut looked = self.looked_at.iter();
        looked.find(|(known, _)| known == job).map(|(_, at)| *at)
    }

    /// Takes that job from those that are left, and says whether it was this one.
    pub(crate) fn end_left(&mut self, job: &Job) -> bool {
        let was_left = self.left.iter().any(|left| left == job);
        self.left.retain(|left| left.id != job.id);
        was_left
    }
}
