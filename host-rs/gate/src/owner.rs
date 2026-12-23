//! What only the user's own request may do, and what a request was instead.

use std::collections::BTreeSet;

use jarvis_program::words::fill;
use serde::Deserialize;

use crate::{Request, facts::FACTS, request::told};

/// A tool that acts on the user's own request alone.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct OwnerOnly {
    /// What it does, as it is said ("stop a process").
    pub action: String,
    /// Those that the user lets act for them may do it too.
    pub allow_delegated: bool,
    /// So may a job that fell due.
    pub allow_scheduled: bool,
    /// So may a request that the PC's sound may have been taken for.
    pub allow_overlap: bool,
    /// Where outside text may come from that does not matter. Without a list none of it does.
    #[serde(deserialize_with = "told")]
    pub allowed_outside: Option<Vec<String>>,
}

impl OwnerOnly {
    /// Why this request may not do it; nothing when it may. `sandboxed` says that all it can change is
    /// the sandbox's.
    pub fn refuses(&self, request: &Request, sandboxed: bool) -> Option<String> {
        let foreign = request.foreign && !sandboxed;
        let asked = !foreign && !matches!(&*request.noted, "timed_out" | "closed");
        let read = self.read(request);
        let held = request.scheduled && !self.allow_scheduled
            || request.overlap && !self.allow_overlap
            || !read.is_empty();
        if (asked || self.allow_delegated && request.delegated) && !held {
            return None;
        }
        let owner = &FACTS.owner;
        let (why, step) = if request.foreign {
            (owner.why.heard.clone(), &owner.step.heard)
        } else if request.overlap && !self.allow_overlap {
            (owner.why.overlap.clone(), &owner.step.overlap)
        } else if !read.is_empty() {
            let why = outside(&read);
            let earlier = why.contains(&owner.earlier);
            let step = &owner.step;
            (
                why,
                if earlier {
                    &step.remembered
                } else {
                    &step.outside
                },
            )
        } else if request.scheduled {
            (owner.why.scheduled.clone(), &owner.step.ask)
        } else {
            (String::new(), &owner.step.ask)
        };
        let why = if why.is_empty() {
            why
        } else {
            format!(", and {why}")
        };
        let with = [("action", &*self.action), ("why", &why), ("step", step)];
        Some(fill(&owner.only, &with))
    }

    /// Where the outside text came from that matters here.
    fn read<'a>(&self, request: &'a Request) -> Vec<&'a str> {
        let Some(allowed) = &self.allowed_outside else {
            return vec![];
        };
        let origins = request.outside.iter().map(String::as_str);
        origins
            .filter(|origin| !allowed.iter().any(|one| one == origin))
            .collect()
    }
}

/// That the request read outside text, and of what kind.
fn outside(origins: &[&str]) -> String {
    let owner = &FACTS.owner;
    let mut kinds: BTreeSet<&str> = BTreeSet::new();
    kinds.extend(
        origins
            .iter()
            .filter_map(|origin| owner.read.get(*origin))
            .map(String::as_str),
    );
    if origins.iter().any(|origin| origin.starts_with("memory")) {
        kinds.insert(&owner.earlier);
    }
    if kinds.is_empty() {
        return owner.why.outside.clone();
    }
    let kinds: Vec<_> = kinds.into_iter().collect();
    format!("{} ({})", owner.why.outside, kinds.join(", "))
}
