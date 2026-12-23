//! Windows: what the drivers tell any user of the drives.
//!
//! Each drive is opened with no rights to read or write it, which needs no administrator, so nobody is asked
//! for a password. An NVMe drive then gives its whole health log. Of another one Windows itself keeps whether it
//! says it fails, with its attributes. What it gives to an administrator only is said to be so.
//!
//! The serial number is in one of the answers, where nothing here reads it.

#[cfg(windows)]
mod calls;

#[cfg(windows)]
pub use ask::read;

use crate::{
    Flaws, Health, Missing, Silent,
    ata::{self, Maker},
    nvme,
};

/// How a drive is connected, as far as it matters here.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Bus {
    Nvme,
    /// SATA, and its forerunner.
    Ata,
    /// A file that is shown as a drive.
    File,
    Other,
}

/// What a drive says it is, from `STORAGE_DEVICE_DESCRIPTOR`.
fn described(answer: &[u8]) -> Option<(String, Bus)> {
    const VENDOR: usize = 12;
    const PRODUCT: usize = 16;
    const BUS: usize = 28;
    let text = |at: usize| {
        // 0: it says none.
        let start = usize::try_from(number(answer, at)?)
            .ok()
            .filter(|start| *start > 0)?;
        let bytes = answer.get(start..)?.iter().take_while(|byte| **byte != 0);
        Some(bytes.map(|byte| char::from(*byte)).collect::<String>())
    };
    let bus = match number(answer, BUS)? {
        3 | 11 => Bus::Ata,
        15 => Bus::File,
        17 => Bus::Nvme,
        _ => Bus::Other,
    };
    // Some drivers give the name in two parts, and others the kind of drive as its maker.
    let vendor = text(VENDOR).filter(|vendor| !["", "ATA", "NVMe"].contains(&vendor.trim()));
    let model = vendor.unwrap_or_default() + &text(PRODUCT).unwrap_or_default();
    Some((crate::plain(&model), bus))
}

/// How large a drive is, from `DISK_GEOMETRY_EX`.
fn size(answer: &[u8]) -> Option<u64> {
    const SIZE: usize = 24;
    let bytes = answer.get(SIZE..SIZE + 8)?.try_into().ok()?;
    Some(u64::from_le_bytes(bytes))
}

/// The numbers of the drives that a volume lies on, from `VOLUME_DISK_EXTENTS`.
fn below(answer: &[u8]) -> Vec<u32> {
    const FIRST: usize = 8;
    const EXTENT: usize = 24;
    let count = number(answer, 0).unwrap_or(0) as usize;
    let (extents, _) = answer
        .get(FIRST..)
        .unwrap_or_default()
        .as_chunks::<EXTENT>();
    extents
        .iter()
        .take(count)
        .filter_map(|extent| number(extent, 0))
        .collect()
}

/// `STORAGE_PROPERTY_QUERY` for the health log.
fn log_question() -> Vec<u8> {
    let question: [u32; 12] = [
        50, // StorageDeviceProtocolSpecificProperty
        0,  // PropertyStandardQuery
        3,  // ProtocolTypeNvme
        2,  // NVMeDataTypeLogPage
        2,  // the page: health
        0,
        SPECIFIC as u32, // where the log is written: right behind this
        nvme::PAGE as u32,
        0,
        0,
        0,
        0,
    ];
    question
        .iter()
        .flat_map(|number| number.to_le_bytes())
        .collect()
}
/// `STORAGE_PROTOCOL_SPECIFIC_DATA`, which the question and the answer hold after two numbers.
const SPECIFIC: usize = 40;
const LOG_ANSWER: usize = 8 + SPECIFIC + nvme::PAGE;

/// The health of an NVMe drive, from `STORAGE_PROTOCOL_DATA_DESCRIPTOR` with the log behind it.
fn logged(answer: &[u8]) -> Option<Health> {
    const OFFSET: usize = 8 + 16;
    const LENGTH: usize = 8 + 20;
    let offset = usize::try_from(number(answer, OFFSET)?).ok()?;
    let is_whole = number(answer, LENGTH)? as usize >= nvme::PAGE && offset >= SPECIFIC;
    let log = answer.get(offset.checked_add(8)?..)?.get(..nvme::PAGE)?;
    nvme::health(log.try_into().ok().filter(|_| is_whole)?)
}

/// The health of another drive, from `STORAGE_PREDICT_FAILURE`: whether it says it fails, and on SATA its
/// attributes. Nothing when neither is told.
///
/// An attribute may be at its maker's limit while the drive does not say it fails. The limits are told to an
/// administrator only, so what is known here is never all.
fn predicted(answer: &[u8], bus: Bus, model: &str, bytes: u64) -> Option<Health> {
    let fails = number(answer, 0)? != 0;
    let attributes = answer.get(4..516)?.try_into().ok().and_then(ata::listed);
    let bare = Health {
        fails,
        missing: Some(Missing::Rights),
        ..Health::default()
    };
    let Some(all) = attributes.filter(|_| bus == Bus::Ata) else {
        // A driver may well say "no" for a drive that it knows nothing of.
        return (fails || bus == Bus::Ata).then_some(bare);
    };
    let maker = Maker::of(model);
    // Some makers count something else in the same figure, which is then far too large.
    let flaws = maker
        .bad_sectors(&all)
        .filter(|count| *count <= bytes / ata::SECTOR);
    Some(Health {
        life_used: maker.life_used(&all),
        flaws: flaws.map(Flaws::BadSectors),
        celsius: ata::degrees(&all),
        hours: ata::hours(&all),
        written: maker.written(&all),
        ..bare
    })
}

fn number(bytes: &[u8], at: usize) -> Option<u32> {
    let bytes = bytes.get(at..at.checked_add(4)?)?.try_into().ok()?;
    Some(u32::from_le_bytes(bytes))
}

/// Why a drive tells nothing, by the number of the error.
fn silence(error: Option<i32>) -> Silent {
    match error {
        Some(5) => Silent::Rights, // ERROR_ACCESS_DENIED
        // What its driver does not know: ERROR_INVALID_FUNCTION, ERROR_NOT_SUPPORTED, ERROR_INVALID_PARAMETER.
        Some(1 | 50 | 87) => Silent::Always,
        _ => Silent::Late,
    }
}

/// Whether there is no drive, or only the place for a card or a disc.
fn is_empty(error: Option<i32>) -> bool {
    // ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND, ERROR_NOT_READY, ERROR_NO_MEDIA_IN_DRIVE
    matches!(error, Some(2 | 3 | 21 | 1112))
}

#[cfg(windows)]
mod ask {
    use std::{
        fs::{File, OpenOptions},
        io,
        os::windows::fs::OpenOptionsExt as _,
        time::{Duration, Instant},
    };

    use windows_sys::Win32::{
        Storage::FileSystem::{
            FILE_SHARE_READ, FILE_SHARE_WRITE, IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
        },
        System::Ioctl::{
            IOCTL_DISK_GET_DRIVE_GEOMETRY_EX, IOCTL_STORAGE_PREDICT_FAILURE,
            IOCTL_STORAGE_QUERY_PROPERTY,
        },
    };

    use super::{
        Bus, LOG_ANSWER, below, calls::ask, described, is_empty, log_question, logged, predicted,
        silence, size,
    };
    use crate::{
        Drive, Health, Silent, Unknown,
        aside::{Work, begin},
    };

    /// Drives are numbered from 0, with gaps where one was taken out.
    const MOST: u32 = 64;

    struct Found {
        model: String,
        /// 0: not known.
        bytes: u64,
        opened: Result<(File, Bus), Silent>,
    }

    /// As [`crate::read`].
    ///
    /// # Errors
    ///
    /// As there.
    pub fn read(time: Duration) -> Result<Vec<Drive>, Unknown> {
        let began = Instant::now();
        let volumes = begin(volumes);
        // Each beside the others, so that one that hangs takes nothing from them.
        let looked: Vec<_> = (0..MOST)
            .map(|number| (number, begin(move || find(number))))
            .collect();
        let half = began + time / 2;
        let mut asked = Vec::new();
        for (number, look) in looked {
            // One that is not there is known to be missing at once, so what hangs is one.
            let found = look.by(half).unwrap_or_else(|| Some(nothing(Silent::Late)));
            let Some(Found {
                model,
                bytes,
                opened,
            }) = found
            else {
                continue;
            };
            let of = model.clone();
            let health: Result<Work<_>, Silent> =
                opened.map(|(drive, bus)| begin(move || health(&drive, bus, &of, bytes)));
            asked.push((number, model, bytes, health));
        }
        if asked.is_empty() {
            return Err(Unknown::NoAnswer);
        }
        if asked.len() == MOST as usize {
            return Err(Unknown::Late); // nothing was looked for, let alone found
        }
        let until = began + time;
        let volumes = volumes.by(until).unwrap_or_default();
        let told = asked
            .into_iter()
            .map(|(number, model, bytes, health)| Drive {
                model,
                bytes,
                folders: volumes
                    .iter()
                    .filter(|(_, drives)| drives.contains(&number))
                    .map(|(letter, _)| format!("{letter}:\\").into())
                    .collect(),
                health: health.and_then(|asked| asked.by(until).unwrap_or(Err(Silent::Late))),
            });
        Ok(told.collect())
    }

    /// Opened to ask its driver, and not to read or write it.
    fn open(name: &str) -> io::Result<File> {
        OpenOptions::new()
            .access_mode(0)
            .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE)
            .open(format!(r"\\.\{name}"))
    }

    /// A drive of which no more is known than that it is there.
    fn nothing(why: Silent) -> Found {
        Found {
            model: String::new(),
            bytes: 0,
            opened: Err(why),
        }
    }

    fn find(number: u32) -> Option<Found> {
        let some = |why: io::Error| {
            let code = why.raw_os_error();
            (!is_empty(code)).then(|| nothing(silence(code)))
        };
        let drive = match open(&format!("PhysicalDrive{number}")) {
            Ok(drive) => drive,
            Err(why) => return some(why),
        };
        let mut answer = [0; 1024];
        // StorageDeviceProperty, PropertyStandardQuery, and room for more that is not used.
        let told = ask(&drive, IOCTL_STORAGE_QUERY_PROPERTY, &[0; 12], &mut answer);
        let (model, bus) = match told.map(|length| described(&answer[..length])) {
            Ok(Some(told)) => told,
            Ok(None) => return Some(nothing(Silent::Always)),
            Err(why) => return some(why),
        };
        let mut answer = [0; 256];
        let told = ask(&drive, IOCTL_DISK_GET_DRIVE_GEOMETRY_EX, &[], &mut answer);
        let bytes = match told {
            Ok(length) => size(&answer[..length]).unwrap_or(0),
            // A card reader without a card. A drive that has broken may not tell its size either.
            Err(why) if bus == Bus::Other && is_empty(why.raw_os_error()) => return None,
            Err(_) => 0,
        };
        (bus != Bus::File).then_some(Found {
            model,
            bytes,
            opened: Ok((drive, bus)),
        })
    }

    fn health(drive: &File, bus: Bus, model: &str, bytes: u64) -> Result<Health, Silent> {
        let told = if bus == Bus::Nvme {
            let mut answer = [0; LOG_ANSWER];
            let question = log_question();
            ask(drive, IOCTL_STORAGE_QUERY_PROPERTY, &question, &mut answer)
                .map(|length| logged(&answer[..length]))
        } else {
            let mut answer = [0; 516];
            ask(drive, IOCTL_STORAGE_PREDICT_FAILURE, &[], &mut answer)
                .map(|length| predicted(&answer[..length], bus, model, bytes))
        };
        match told {
            Ok(told) => told.ok_or(Silent::Always),
            Err(why) => Err(silence(why.raw_os_error())),
        }
    }

    /// The letter of each volume of this computer, with the drives that it lies on.
    fn volumes() -> Vec<(char, Vec<u32>)> {
        let read = |letter: char| {
            let volume = open(&format!("{letter}:")).ok()?;
            let mut answer = [0; 1024];
            let ask = ask(
                &volume,
                IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
                &[],
                &mut answer,
            );
            Some((letter, below(&answer[..ask.ok()?])))
        };
        ('A'..='Z').filter_map(read).collect()
    }
}

#[cfg(test)]
#[expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]
mod tests {
    use super::*;
    use crate::{Critical, Spare, ata::tests::sector};

    fn put(bytes: &mut [u8], at: usize, number: u32) {
        bytes[at..at + 4].copy_from_slice(&number.to_le_bytes());
    }

    /// What a driver describes: maker, name and serial number behind the numbers.
    fn description(vendor: Option<&str>, product: &str, bus: u32) -> Vec<u8> {
        let mut answer = vec![0; 40];
        put(&mut answer, 28, bus);
        for (at, text) in [
            (12, vendor),
            (16, Some(product)),
            (24, Some("MADEUPSERIAL")),
        ] {
            let Some(text) = text else { continue };
            let start = answer.len() as u32;
            put(&mut answer, at, start);
            answer.extend(text.bytes().chain([0]));
        }
        answer
    }

    #[test]
    fn a_drive_is_described_without_its_serial_number() {
        for (vendor, product, bus, expected) in [
            (None, "Orbit SSD 1TB   ", 11, ("Orbit SSD 1TB", Bus::Ata)),
            (Some("NVMe    "), "Orbit SSD", 17, ("Orbit SSD", Bus::Nvme)),
            (
                Some("Samsung "),
                "SSD 860 PRO",
                3,
                ("Samsung SSD 860 PRO", Bus::Ata),
            ),
            (
                Some("Msft    "),
                "Virtual Disk",
                15,
                ("Msft Virtual Disk", Bus::File),
            ),
            (Some("Orbit"), " Stick", 7, ("Orbit Stick", Bus::Other)),
        ] {
            let read = described(&description(vendor, product, bus)).unwrap();
            assert_eq!(read, (expected.0.to_owned(), expected.1));
        }
        // Cut short, or pointing outside of itself.
        assert_eq!(described(&[0; 20]), None);
        let mut wrong = description(None, "Orbit", 17);
        put(&mut wrong, 16, 9999);
        assert_eq!(described(&wrong), Some((String::new(), Bus::Nvme)));
    }

    #[test]
    fn size_and_volumes_are_read_byte_by_byte() {
        let mut answer = vec![0xff; 24];
        answer.extend(1_000_204_886_016_u64.to_le_bytes());
        assert_eq!(size(&answer), Some(1_000_204_886_016));
        assert_eq!(size(&answer[..30]), None);

        let mut answer = vec![0; 8 + 24 * 2];
        put(&mut answer, 0, 2);
        put(&mut answer, 8, 3);
        put(&mut answer, 32, 1);
        assert_eq!(below(&answer), [3, 1]);
        put(&mut answer, 0, 1);
        assert_eq!(below(&answer), [3]);
        put(&mut answer, 0, 9999);
        assert_eq!(below(&answer), [3, 1]);
        assert_eq!(below(&[]), [0; 0]);
    }

    #[test]
    fn the_health_log_is_asked_for_and_read_where_the_answer_says_it_is() {
        let question = log_question();
        assert_eq!(question.len(), 8 + SPECIFIC);
        assert_eq!(
            (question[0], question[8], question[12], question[16]),
            (50, 3, 2, 2)
        );

        let mut answer = vec![0; LOG_ANSWER + 16];
        put(&mut answer, 8 + 16, SPECIFIC as u32);
        put(&mut answer, 8 + 20, 512);
        let log = 8 + SPECIFIC;
        answer[log] = 0b10;
        answer[log + 3..log + 6].copy_from_slice(&[100, 10, 42]);
        let health = logged(&answer).unwrap();
        assert_eq!(health.critical, [Critical::Temperature]);
        assert_eq!(health.life_used, Some(42));
        assert_eq!(
            health.spare,
            Some(Spare {
                left: 100,
                least: 10
            })
        );
        for (at, wrong) in [(8 + 16, 8), (8 + 16, u32::MAX), (8 + 20, 100)] {
            let mut answer = answer.clone();
            put(&mut answer, at, wrong);
            assert_eq!(logged(&answer), None, "{at} {wrong}");
        }
        put(&mut answer, 8 + 16, SPECIFIC as u32 + 16);
        assert_ne!(logged(&answer), Some(health));
        assert_eq!(logged(&[0; 40]), None);
    }

    #[test]
    fn what_windows_keeps_of_a_sata_drive_is_read_with_its_attributes() {
        let answer = |fails: u32, sector: [u8; 512]| [&fails.to_le_bytes()[..], &sector].concat();
        let attributes = sector(&[
            (5, 100, 3),
            (9, 97, 5000),
            (177, 88, 90),
            (190, 60, 40),
            (241, 99, 1000),
        ]);
        let read = predicted(
            &answer(0, attributes),
            Bus::Ata,
            "Samsung SSD 860 PRO 512GB",
            512_110_190_592,
        );
        let expected = Health {
            life_used: Some(12),
            flaws: Some(Flaws::BadSectors(3)),
            celsius: Some(40.0),
            hours: Some(5000),
            written: Some(512_000),
            missing: Some(Missing::Rights), // the limits
            ..Health::default()
        };
        assert_eq!(read, Some(expected));
        // More bad sectors than a drive of this size has sectors, and one that does not know its size.
        for bytes in [1024, 0] {
            let read = predicted(&answer(0, attributes), Bus::Ata, "Orbit", bytes).unwrap();
            assert_eq!(read.flaws, None);
        }

        // Whether it fails is told, and the rest is not.
        let bare = |fails, bus| predicted(&answer(fails, [0; 512]), bus, "Orbit", 0);
        let told = bare(1, Bus::Ata).unwrap();
        assert_eq!((told.fails, told.missing), (true, Some(Missing::Rights)));
        let told = bare(0, Bus::Ata).unwrap();
        assert_eq!((told.fails, told.missing), (false, Some(Missing::Rights)));
        assert_eq!(bare(0, Bus::Other), None);
        assert!(bare(1, Bus::Other).unwrap().fails);
        // No attributes of a SATA drive, whatever they look like.
        assert_eq!(
            predicted(&answer(0, attributes), Bus::Other, "Orbit", 0),
            None
        );
        assert_eq!(predicted(&[0; 4], Bus::Ata, "Orbit", 0), None);
    }

    #[test]
    fn why_a_drive_says_nothing_is_told_apart() {
        for (error, why) in [
            (Some(5), Silent::Rights),
            (Some(1), Silent::Always),
            (Some(50), Silent::Always),
            (Some(1117), Silent::Late), // ERROR_IO_DEVICE, as from one that breaks
            (None, Silent::Late),
        ] {
            assert_eq!(silence(error), why, "{error:?}");
            assert!(!is_empty(error), "{error:?}");
        }
        assert!([2, 21].into_iter().all(|error| is_empty(Some(error))));
    }
}
