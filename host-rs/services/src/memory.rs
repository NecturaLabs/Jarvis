//! Whether the model fits into the memory that is free beside what runs (ADR 0029).
//!
//! Strata reads the model into RAM. Beside a game, a load that does not fit makes the kernel stop a
//! program. So before the server starts or restarts, the size of the model is held against
//! `MemAvailable`, and a load that leaves less than `strata.min_free_ram_mib` is refused.

use std::{fs, path::Path};

use rustix::process::getuid;
use serde_json::{Map, Value, json};

use crate::{
    contract::said, place::Place, runconfig::read_run_config, strata::Strata, units::STRATA,
};

/// What the model needs, held against what there is.
#[derive(Debug)]
pub struct Verdict {
    /// `None` when the model's file is not known or not there. Other checks say so.
    pub need: Option<u64>,
    /// With `credit` in it. `None` when the kernel does not say.
    pub available: Option<u64>,
    /// What has to stay free.
    pub margin: u64,
    /// What a server that stops first gives back.
    pub credit: u64,
    /// `strata.allow_low_ram`.
    pub allowed: bool,
    /// Strata itself keeps in RAM only what fits (`strata.resident_experts`).
    pub resident: bool,
    pub model: Option<String>,
}

impl Verdict {
    /// Whether the load must not be made.
    pub fn short(&self) -> bool {
        let (Some(need), Some(available)) = (self.need, self.available) else {
            return false;
        };
        !self.allowed && available < need.saturating_add(self.margin)
    }

    /// The figures in a line. Empty when one is not known.
    pub fn summary(&self) -> String {
        let (Some(need), Some(available)) = (self.need, self.available) else {
            return String::new();
        };
        let margin = ("margin", gib(self.margin));
        let available = ("available", gib(available));
        let figures = if self.resident {
            said("memory_resident", &[available, margin])
        } else {
            said("memory_needed", &[("need", gib(need)), available, margin])
        };
        match self.allowed {
            true => said("memory_allowed", &[("figures", figures)]),
            false => figures,
        }
    }

    /// Why the load is refused, and what helps.
    pub fn why(&self) -> String {
        said("memory_short", &[("figures", self.summary())])
    }

    /// What the audit log keeps of a refusal. `place` says what was to load the model.
    pub fn event(&self, place: &str) -> Map<String, Value> {
        let event = json!({
            "where": place,
            "need": self.need,
            "available": self.available,
            "margin": self.margin,
            "credit": self.credit,
            "path": self.model.as_deref().unwrap_or_default(),
        });
        event.as_object().cloned().unwrap_or_default()
    }
}

/// Holds the model that `strata` serves against the memory that is free once the server, if it
/// runs, has given back its own.
pub fn check(strata: &Strata, place: &Place) -> Verdict {
    let model = read_run_config(strata).ok().and_then(|run| run.model());
    of_model(model, strata.resident_experts, strata, place)
}

/// The same for another `model`, of which Strata keeps in RAM only what fits when it is `resident`.
pub fn of_model(model: Option<String>, resident: bool, strata: &Strata, place: &Place) -> Verdict {
    let size = |path: &String| fs::metadata(path).ok().map(|found| found.len());
    let credit = held(place, STRATA);
    Verdict {
        need: match model.as_ref() {
            Some(_) if resident => Some(0),
            Some(model) => size(model),
            None => None,
        },
        available: available(place).map(|free| free + credit),
        margin: strata.min_free_ram_mib << 20,
        credit,
        allowed: strata.allow_low_ram,
        resident,
        model,
    }
}

/// What a program can have without swapping, in bytes.
fn available(place: &Place) -> Option<u64> {
    let text = fs::read_to_string(&place.meminfo).ok()?;
    let line = text
        .lines()
        .find_map(|line| line.strip_prefix("MemAvailable:"))?;
    let kib: u64 = line.split_whitespace().next()?.parse().ok()?;
    Some(kib << 10)
}

/// The memory of its own that a unit holds, in bytes. `MemAvailable` leaves it out, and has the
/// page cache in it already.
fn held(place: &Place, unit: &str) -> u64 {
    let user = getuid().as_raw();
    let slice = format!("user.slice/user-{user}.slice/user@{user}.service");
    let stat = below(&place.cgroups.join(slice), unit);
    let own = stat.and_then(|stat| {
        let line = stat.lines().find_map(|line| line.strip_prefix("anon "))?;
        line.trim().parse().ok()
    });
    own.unwrap_or(0)
}

/// The `memory.stat` of the folder called `unit` somewhere below `folder`.
fn below(folder: &Path, unit: &str) -> Option<String> {
    let found = fs::read_to_string(folder.join(unit).join("memory.stat"));
    found.ok().or_else(|| {
        let inner = fs::read_dir(folder).ok()?.flatten();
        let mut inner = inner.filter(|entry| entry.file_type().is_ok_and(|kind| kind.is_dir()));
        inner.find_map(|entry| below(&entry.path(), unit))
    })
}

fn gib(bytes: u64) -> String {
    #[expect(clippy::cast_precision_loss, reason = "one digit is shown")]
    let gib = bytes as f64 / f64::from(1 << 30);
    format!("{gib:.1} GiB")
}

#[cfg(test)]
mod tests {
    use super::*;

    const GIB: u64 = 1 << 30;

    fn verdict(need: Option<u64>, available: Option<u64>) -> Verdict {
        Verdict {
            need,
            available,
            margin: 4 * GIB,
            credit: 0,
            allowed: false,
            resident: false,
            model: None,
        }
    }

    #[test]
    fn a_load_may_use_all_but_the_margin() {
        assert!(!verdict(Some(20 * GIB), Some(24 * GIB)).short());
        assert!(verdict(Some(20 * GIB), Some(24 * GIB - 1)).short());
        assert!(verdict(Some(20 * GIB), Some(GIB)).short());
        assert!(verdict(Some(u64::MAX), Some(GIB)).short());
    }

    #[test]
    fn what_is_not_known_or_allowed_refuses_nothing() {
        assert!(!verdict(None, Some(0)).short());
        assert!(!verdict(Some(GIB), None).short());
        let allowed = Verdict {
            allowed: true,
            ..verdict(Some(GIB), Some(0))
        };
        assert!(!allowed.short());
        let said = "needs about 1.0 GiB, 0.0 GiB available, 4.0 GiB kept free; \
                    loading anyway: strata.allow_low_ram is on";
        assert_eq!(allowed.summary(), said);
    }
}
