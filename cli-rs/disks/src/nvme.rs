//! The health log of NVMe, which every such drive fills in alike (page 2, 512 bytes).

#[cfg(any(windows, test))]
use crate::{Critical, Flaws, Health, Spare, health::celsius};

#[cfg(any(windows, test))]
pub const PAGE: usize = 512;
/// What a unit of written data is, in bytes.
pub const UNIT: u64 = 512_000;

/// Nothing when the log is empty, as from a driver that has none.
#[cfg(any(windows, test))]
pub fn health(log: &[u8; PAGE]) -> Option<Health> {
    const WARNINGS: [Critical; 8] = [
        Critical::Spare,
        Critical::Temperature,
        Critical::Unreliable,
        Critical::ReadOnly,
        Critical::Backup,
        Critical::LastingMemory,
        Critical::Other,
        Critical::Other,
    ];
    if log.iter().all(|byte| *byte == 0) {
        return None;
    }
    // Sixteen bytes. No drive comes near what eight hold.
    let large = |at: usize| {
        let bytes = log[at..at + 16].iter().rev();
        let whole = bytes.fold(0_u128, |sum, byte| sum << 8 | u128::from(*byte));
        u64::try_from(whole).unwrap_or(u64::MAX)
    };
    let warnings = WARNINGS.into_iter().enumerate();
    Some(Health {
        critical: warnings
            .filter(|(bit, _)| log[0] >> bit & 1 == 1)
            .map(|(_, warning)| warning)
            .collect(),
        life_used: Some(log[5].into()),
        spare: Spare::told(log[3].into(), log[4].into()),
        flaws: Some(Flaws::MediaErrors(large(160))),
        celsius: celsius(u16::from_le_bytes([log[1], log[2]]).into()),
        hours: Some(large(128)).filter(|hours| *hours > 0),
        written: Some(large(48).saturating_mul(UNIT)),
        ..Health::default()
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_log_is_read_byte_by_byte() {
        let mut log = [0; PAGE];
        assert_eq!(health(&log), None);
        log[0] = 0b1000_1100;
        log[1..3].copy_from_slice(&[0x3b, 0x01]); // 315 K
        log[3..6].copy_from_slice(&[7, 10, 103]);
        log[32] = 1; // read, not written
        log[48..52].copy_from_slice(&[0x00, 0x00, 0x01, 0x00]);
        log[128..130].copy_from_slice(&[0x88, 0x13]);
        log[160] = 2;
        let expected = Health {
            critical: vec![Critical::Unreliable, Critical::ReadOnly, Critical::Other],
            life_used: Some(103),
            spare: Some(Spare { left: 7, least: 10 }),
            flaws: Some(Flaws::MediaErrors(2)),
            celsius: Some(315.0 - 273.15),
            hours: Some(5000),
            written: Some(65_536 * 512_000),
            ..Health::default()
        };
        assert_eq!(health(&log), Some(expected));
        log[3..5].fill(0);
        assert_eq!(health(&log).and_then(|health| health.spare), None);
        log[48..64].fill(0xff);
        assert_eq!(
            health(&log).and_then(|health| health.written),
            Some(u64::MAX)
        );
    }
}
