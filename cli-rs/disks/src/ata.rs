//! What the attributes of a SATA drive mean. Each maker gives the same number a meaning of its own, so only
//! those are used that the drive database of smartmontools explains.

/// Bytes of what drives count in.
pub const SECTOR: u64 = 512;

/// One attribute of a drive.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Attribute {
    pub id: u8,
    /// The maker's grade, mostly from 100 down.
    pub value: u32,
    /// What is counted, when it is known.
    pub count: Option<u64>,
}

/// How often each block was written on average, on Samsung's.
pub const SAMSUNG_WEAR: u8 = 177;
/// What was written, on most.
pub const WRITTEN: u8 = 241;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Maker {
    Samsung,
    /// Crucial's own from the M500 on. The ones before count the other way round.
    Crucial,
    Intel,
    Other,
}

impl Maker {
    pub fn of(model: &str) -> Self {
        let model = model.to_ascii_lowercase();
        let begins = |start: &str| model.starts_with(start);
        let after = |start: &str| model.strip_prefix(start);
        let crucial = after("crucial_ct").or_else(|| after("ct"));
        let is_crucial =
            |rest: &str| rest.starts_with(|c: char| c.is_ascii_digit()) && rest.contains("ssd");
        if ["samsung ssd ", "samsung mz", "mz7"]
            .into_iter()
            .any(begins)
        {
            Self::Samsung
        } else if crucial.is_some_and(is_crucial) {
            Self::Crucial
        } else if begins("intel ssd") {
            Self::Intel
        } else {
            Self::Other
        }
    }

    /// In percent, from the grades that say how much of its life is left.
    pub fn life_used(self, all: &[Attribute]) -> Option<u32> {
        let id = match self {
            Self::Samsung => SAMSUNG_WEAR,
            Self::Crucial => 202,
            Self::Intel => 233,
            Self::Other => return None,
        };
        100_u32.checked_sub(find(all, id)?.value)
    }

    /// In bytes.
    pub fn written(self, all: &[Attribute]) -> Option<u64> {
        let (id, unit) = match self {
            Self::Samsung => (WRITTEN, SECTOR),
            Self::Crucial => (246, SECTOR),
            Self::Intel => (WRITTEN, 32 << 20),
            Self::Other => return None,
        };
        find(all, id)?.count?.checked_mul(unit)
    }
}

pub fn find(all: &[Attribute], id: u8) -> Option<&Attribute> {
    all.iter().find(|attribute| attribute.id == id)
}

/// The attributes as the drive itself lists them, in 512 bytes. Nothing when they are no such list.
#[cfg(any(windows, test))]
pub fn listed(sector: &[u8; 512]) -> Option<Vec<Attribute>> {
    const FIRST: usize = 2;
    const SIZE: usize = 12;
    const MOST: usize = 30;
    // The last byte makes the sum of all of them 0.
    if sector
        .iter()
        .fold(0_u8, |sum, byte| sum.wrapping_add(*byte))
        != 0
    {
        return None;
    }
    let entries = sector[FIRST..].as_chunks::<SIZE>().0.iter().take(MOST);
    let all: Vec<_> = entries
        .filter(|entry| entry[0] != 0)
        .map(|entry| Attribute {
            id: entry[0],
            value: entry[3].into(),
            count: Some(
                entry[5..11]
                    .iter()
                    .rev()
                    .fold(0, |sum, byte| sum << 8 | u64::from(*byte)),
            ),
        })
        .collect();
    (!all.is_empty()).then_some(all)
}

/// What UDisks reads out of the attributes elsewhere.
#[cfg(any(windows, test))]
impl Maker {
    /// Those a drive replaced and those it waits to replace.
    pub fn bad_sectors(self, all: &[Attribute]) -> Option<u64> {
        let count = |id| Some(find(all, id)?.count? & 0xffff_ffff);
        // On Crucial's the second goes between 0 and 1 by itself.
        let waiting = count(197).filter(|_| self != Self::Crucial);
        match (count(5), waiting) {
            (None, None) => None,
            (replaced, waiting) => Some(replaced.unwrap_or(0) + waiting.unwrap_or(0)),
        }
    }
}

/// How long it has been on. Some old drives count minutes, which is more than any drive has lived.
#[cfg(any(windows, test))]
pub fn hours(all: &[Attribute]) -> Option<u64> {
    const LONGEST: u64 = 200_000;
    let hours = find(all, 9)?.count? & 0x00ff_ffff; // above them is something else on some
    (1..=LONGEST).contains(&hours).then_some(hours)
}

#[cfg(any(windows, test))]
pub fn degrees(all: &[Attribute]) -> Option<f64> {
    let mut found = [194, 190].into_iter().filter_map(|id| find(all, id)?.count);
    // Above the lowest byte are the least and the most.
    let degrees = found.next()? & 0xff;
    (1..=125)
        .contains(&degrees)
        .then(|| f64::from(degrees as u8))
}

#[cfg(test)]
#[expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]
pub mod tests {
    use super::*;

    /// A drive's own list of attributes: number, grade and count of each.
    pub fn sector(attributes: &[(u8, u8, u64)]) -> [u8; 512] {
        let mut sector = [0; 512];
        sector[0] = 1;
        for (at, (id, value, count)) in attributes.iter().enumerate() {
            let entry = &mut sector[2 + 12 * at..][..12];
            entry[0] = *id;
            entry[3] = *value;
            entry[4] = 1; // the worst grade, which says nothing here
            entry[5..11].copy_from_slice(&count.to_le_bytes()[..6]);
        }
        let sum = sector
            .iter()
            .fold(0_u8, |sum, byte| sum.wrapping_add(*byte));
        sector[511] = sum.wrapping_neg();
        sector
    }

    #[test]
    fn a_list_is_read_byte_by_byte_and_only_when_it_is_whole() {
        let mut bytes = sector(&[(9, 98, 0x0302_0100_1388), (194, 60, 0x0030_0010_0028)]);
        let all = listed(&bytes).unwrap();
        let ids: Vec<_> = all.iter().map(|one| (one.id, one.value)).collect();
        assert_eq!(ids, [(9, 98), (194, 60)]);
        assert_eq!((hours(&all), degrees(&all)), (Some(5000), Some(40.0)));
        bytes[5] ^= 1;
        assert_eq!(listed(&bytes), None);
        assert_eq!(listed(&[0; 512]), None);
    }

    #[test]
    fn each_maker_is_read_in_its_own_way() {
        let all = [
            (5, 100, 2),
            (SAMSUNG_WEAR, 95, 20),
            (197, 100, 1),
            (202, 60, 40),
            (233, 88, 0),
            (WRITTEN, 99, 1000),
            (246, 100, 3000),
        ];
        let all = listed(&sector(&all)).unwrap();
        let read = |model| {
            let maker = Maker::of(model);
            (
                maker.life_used(&all),
                maker.written(&all),
                maker.bad_sectors(&all),
            )
        };
        let samsung = (Some(5), Some(512_000), Some(3));
        assert_eq!(read("Samsung SSD 860 PRO 512GB"), samsung);
        assert_eq!(read("SAMSUNG MZ7LN512HMJP"), samsung);
        assert_eq!(
            read("CT1000MX500SSD1"),
            (Some(40), Some(1_536_000), Some(2))
        );
        assert_eq!(
            read("INTEL SSDSC2CT240A3"),
            (Some(12), Some(1000 << 25), Some(3))
        );
        for other in ["SAMSUNG HD103SJ", "SSDSC2KB480G7R", "CT scanner", ""] {
            assert_eq!(read(other), (None, None, Some(3)), "{other}");
        }
        assert_eq!(Maker::Other.bad_sectors(&[]), None);
        assert_eq!((hours(&[]), degrees(&[])), (None, None));
    }
}
