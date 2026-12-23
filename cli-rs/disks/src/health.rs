//! What a drive says of itself, and which of it is a warning.

use std::time::Duration;

/// From how much of its life a drive is worn, in percent.
const WORN: u32 = 90;
/// From when on its figures are too old to be told of as if they were of now.
const OLD: Duration = Duration::from_hours(1);

/// What a drive says of itself. What it does not tell is unknown and never taken as good.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Health {
    /// The drive itself expects to fail.
    pub fails: bool,
    pub critical: Vec<Critical>,
    /// How many of its figures are at the limit that its maker set.
    pub at_limit: u32,
    /// How much of the life its maker expects is used, in percent. It may be more than 100.
    pub life_used: Option<u32>,
    pub spare: Option<Spare>,
    pub flaws: Option<Flaws>,
    pub celsius: Option<f64>,
    /// How long it has been on.
    pub hours: Option<u64>,
    /// Bytes, over its whole life.
    pub written: Option<u64>,
    /// Why it has figures that are not here.
    pub missing: Option<Missing>,
    /// How long ago it said all this. A drive that sleeps is not asked, and one that breaks may not answer.
    pub age: Duration,
}

/// Why some of a drive's figures are not told.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Missing {
    /// They did not come in time, or not at all.
    Late,
    /// The system gives them to an administrator only.
    Rights,
    /// The system does not give them for such a drive.
    Untold,
}

/// Why a drive has no health to tell of. None of these is a healthy one.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Silent {
    /// It has no figures, or nothing here can read them, as with many behind USB, a RAID card or in a virtual
    /// computer.
    Always,
    /// It was not asked yet, as when it has slept since the computer started.
    SoFar,
    /// The system tells it to an administrator only.
    Rights,
    /// It was asked and gave no answer, or none in time.
    Late,
}

/// The blocks a drive keeps to replace worn ones, in percent.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Spare {
    pub left: u32,
    /// At this the drive warns.
    pub least: u32,
}

impl Spare {
    /// A virtual drive leaves both at 0, which says nothing.
    pub fn told(left: u32, least: u32) -> Option<Self> {
        (left > 0 || least > 0).then_some(Self { left, least })
    }
}

/// Data it could not keep or read, counted as its kind of drive does.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Flaws {
    BadSectors(u64),
    MediaErrors(u64),
}

/// The critical warnings of NVMe.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Critical {
    Spare,
    Temperature,
    Unreliable,
    ReadOnly,
    /// What keeps its memory when the power goes.
    Backup,
    LastingMemory,
    Other,
}

/// Something that is worth a look.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Warning {
    Fails,
    Critical(Critical),
    AtLimit(u32),
    Spare(Spare),
    Flaws(Flaws),
    Worn(u32),
}

impl Flaws {
    pub fn count(self) -> u64 {
        match self {
            Self::BadSectors(count) | Self::MediaErrors(count) => count,
        }
    }
}

impl Health {
    /// How long ago it said this, when that is long.
    pub fn old(&self) -> Option<Duration> {
        Some(self.age).filter(|age| *age >= OLD)
    }

    /// The worst first.
    pub fn warnings(&self) -> Vec<Warning> {
        let spare = self.spare.filter(|spare| spare.left <= spare.least);
        let critical = self.critical.iter().copied();
        // The figure says it better.
        let critical = critical.filter(|one| *one != Critical::Spare || spare.is_none());
        let at_limit = Some(self.at_limit).filter(|count| *count > 0);
        let flaws = self.flaws.filter(|flaws| flaws.count() > 0);
        let worn = self.life_used.filter(|used| *used >= WORN);
        (self.fails.then_some(Warning::Fails).into_iter())
            .chain(critical.map(Warning::Critical))
            .chain(at_limit.map(Warning::AtLimit))
            .chain(spare.map(Warning::Spare))
            .chain(flaws.map(Warning::Flaws))
            .chain(worn.map(Warning::Worn))
            .collect()
    }
}

/// 0 is a drive that does not say it.
#[cfg(any(target_os = "linux", target_os = "macos", windows, test))]
pub fn celsius(kelvin: f64) -> Option<f64> {
    (kelvin > 0.0).then_some(kelvin - 273.15)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_figure_is_a_warning_only_from_its_limit() {
        let spare = |left| Some(Spare { left, least: 10 });
        let well = Health {
            life_used: Some(89),
            spare: spare(11),
            flaws: Some(Flaws::BadSectors(0)),
            celsius: Some(90.0),
            ..Health::default()
        };
        assert_eq!(well.warnings(), []);
        assert_eq!(Health::default().warnings(), []);
        let ill = Health {
            fails: true,
            critical: vec![Critical::Spare, Critical::ReadOnly],
            at_limit: 2,
            life_used: Some(90),
            spare: spare(10),
            flaws: Some(Flaws::MediaErrors(1)),
            ..Health::default()
        };
        let expected = [
            Warning::Fails,
            Warning::Critical(Critical::ReadOnly),
            Warning::AtLimit(2),
            Warning::Spare(Spare {
                left: 10,
                least: 10,
            }),
            Warning::Flaws(Flaws::MediaErrors(1)),
            Warning::Worn(90),
        ];
        assert_eq!(ill.warnings(), expected);
        let only_said = Health {
            critical: vec![Critical::Spare],
            ..Health::default()
        };
        assert_eq!(only_said.warnings(), [Warning::Critical(Critical::Spare)]);
    }
}
