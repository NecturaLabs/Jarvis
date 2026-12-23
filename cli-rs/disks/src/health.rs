//! What a drive says of itself, and which of it is a warning.

/// From how much of its life a drive is worn, in percent.
const WORN: u32 = 90;

/// What a drive says of itself. What it does not tell is unknown and never taken as good.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Health {
    /// The drive itself expects to fail.
    pub fails: bool,
    pub critical: Vec<Critical>,
    /// How much of the life its maker expects is used, in percent. It may be more than 100.
    pub life_used: Option<u32>,
    pub spare: Option<Spare>,
    pub flaws: Option<Flaws>,
    pub celsius: Option<f64>,
    /// How long it has been on.
    pub hours: Option<u64>,
    /// Bytes, over its whole life.
    pub written: Option<u64>,
    /// Some of its figures did not come.
    pub lacks_figures: bool,
}

/// The blocks a drive keeps to replace worn ones, in percent.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Spare {
    pub left: u32,
    /// At this the drive warns.
    pub least: u32,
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
    /// The worst first.
    pub fn warnings(&self) -> Vec<Warning> {
        let spare = self.spare.filter(|spare| spare.left <= spare.least);
        let critical = self.critical.iter().copied();
        // The figure says it better.
        let critical = critical.filter(|one| *one != Critical::Spare || spare.is_none());
        let flaws = self.flaws.filter(|flaws| flaws.count() > 0);
        let worn = self.life_used.filter(|used| *used >= WORN);
        (self.fails.then_some(Warning::Fails).into_iter())
            .chain(critical.map(Warning::Critical))
            .chain(spare.map(Warning::Spare))
            .chain(flaws.map(Warning::Flaws))
            .chain(worn.map(Warning::Worn))
            .collect()
    }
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
            life_used: Some(90),
            spare: spare(10),
            flaws: Some(Flaws::MediaErrors(1)),
            ..Health::default()
        };
        let expected = [
            Warning::Fails,
            Warning::Critical(Critical::ReadOnly),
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
