//! What is said of a drive. Who asks knows what the user calls it, and how they read a temperature.

use std::fmt::{self, Display};

use crate::{Critical, Drive, Flaws, Health, Missing, Unknown, Warning};

pub const NO_DRIVES: &str = "no drive was found that could tell of its health";
const SILENT: &str = "tells nothing about its health";
const WELL: &str = "reports no problem";

/// A part of a sentence, as all here.
impl Display for Unknown {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        to.write_str("the health of the drives is not known: ")?;
        to.write_str(match self {
            Self::NoSource => "Jarvis cannot read it on this system",
            Self::NoAnswer if cfg!(windows) => "Windows says nothing of any drive",
            Self::NoAnswer if cfg!(target_os = "macos") => "macOS says nothing of any drive",
            Self::NoAnswer => "UDisks, which watches them, is missing or not running",
            Self::Late if cfg!(windows) => "Windows did not answer in time",
            Self::Late if cfg!(target_os = "macos") => "macOS did not answer in time",
            Self::Late => "UDisks, which watches them, did not answer in time",
        })
    }
}

impl Display for Missing {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        to.write_str(match self {
            Self::Late => "not all of its figures came",
            Self::Rights => "Windows does not tell the rest without administrator rights",
            Self::Untold => "macOS does not tell the rest",
            Self::AllForRights => "Windows does not tell its health without administrator rights",
            Self::AllLate => "did not tell its health in time",
        })
    }
}

/// What a drive does or has, to be said after its name.
impl Display for Warning {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        let counted = |count: u64, one, many| {
            let what = if count == 1 { one } else { many };
            format!("has {count} {what}")
        };
        match self {
            Self::Fails => to.write_str("says it is failing"),
            Self::Critical(critical) => critical.fmt(to),
            Self::Spare(spare) => write!(
                to,
                "has only {} percent of its spare blocks left",
                spare.left
            ),
            Self::Flaws(Flaws::BadSectors(count)) => {
                to.write_str(&counted(*count, "bad sector", "bad sectors"))
            }
            Self::Flaws(Flaws::MediaErrors(count)) => {
                to.write_str(&counted(*count, "media error", "media errors"))
            }
            Self::Worn(used) => write!(to, "has used {used} percent of its life"),
        }
    }
}

impl Display for Critical {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        to.write_str(match self {
            Self::Spare => "warns that its spare blocks run out",
            Self::Temperature => "warns that it is too hot or too cold",
            Self::Unreliable => "warns that it has become unreliable",
            Self::ReadOnly => "warns that it can only be read any more",
            Self::Backup => "warns that its memory is lost when the power goes",
            Self::LastingMemory => "warns that its lasting memory has become unreliable",
            Self::Other => "has a critical warning",
        })
    }
}

/// One line of a report: what the drive is called there, its model and size, and all that it says.
pub fn line(drive: &Drive, label: &str, degrees: impl Fn(f64) -> String) -> String {
    let size = (drive.bytes > 0).then(|| size(drive.bytes));
    let model = Some(drive.model.clone()).filter(|model| !model.is_empty());
    let what: Vec<String> = model.into_iter().chain(size).collect();
    let what = match what.as_slice() {
        [] => String::new(),
        what => format!(" ({})", what.join(", ")),
    };
    let said = match &drive.health {
        Some(health) => told(health, degrees).join(", "),
        None => SILENT.to_owned(),
    };
    format!("{label}{what}: {said}.")
}

fn told(health: &Health, degrees: impl Fn(f64) -> String) -> Vec<String> {
    if let Some(missing) = health.missing.filter(|_| health.is_silent()) {
        return vec![missing.to_string()];
    }
    let warnings = health.warnings();
    let mut said: Vec<String> = warnings.iter().map(ToString::to_string).collect();
    if said.is_empty() {
        said.push(WELL.to_owned());
    }
    match health.life_used {
        Some(used) if !warnings.contains(&Warning::Worn(used)) => {
            said.push(format!("{used}% of its life used"));
        }
        Some(_) => {}
        // Why it is not told is said below.
        None if matches!(health.missing, Some(Missing::Rights | Missing::Untold)) => {}
        None => said.push("how much of its life is used is not known".to_owned()),
    }
    if let Some(spare) = health.spare
        && !warnings.contains(&Warning::Spare(spare))
    {
        said.push(format!("{}% of its spare blocks left", spare.left));
    }
    match health.flaws {
        Some(Flaws::BadSectors(0)) => said.push("no bad sectors".to_owned()),
        Some(Flaws::MediaErrors(0)) => said.push("no media errors".to_owned()),
        _ => {}
    }
    said.extend(health.celsius.map(degrees));
    said.extend(health.hours.map(|hours| {
        let unit = if hours == 1 { "hour" } else { "hours" };
        format!("on for {hours} {unit}")
    }));
    said.extend(
        health
            .written
            .map(|bytes| format!("{} written", size(bytes))),
    );
    said.extend(health.missing.map(|missing| missing.to_string()));
    said
}

/// The drives in a few parts of a sentence: how many are well, and which is the most worn.
pub fn summary(drives: &[Drive], name: impl Fn(&Drive) -> String) -> Vec<String> {
    let all = drives.len();
    if all == 0 {
        return vec![NO_DRIVES.to_owned()];
    }
    let (mut well, mut ill, mut silent) = (0, 0, 0);
    for drive in drives {
        match &drive.health {
            None => silent += 1,
            Some(health) if health.is_silent() => silent += 1,
            Some(health) if health.warnings().is_empty() => well += 1,
            Some(_) => ill += 1,
        }
    }
    let part = |count: usize, one: &str, many: &str| match (count, all) {
        (0, _) => None,
        (1, 1) => Some(format!("the drive {one}")),
        (1, _) => Some(format!("1 of {all} drives {one}")),
        _ if count == all => Some(format!("all {all} drives {many}")),
        _ => Some(format!("{count} of {all} drives {many}")),
    };
    let mut said: Vec<String> = [
        part(ill, "needs a look", "need a look"),
        part(well, WELL, "report no problem"),
        part(silent, SILENT, "tell nothing about their health"),
    ]
    .into_iter()
    .flatten()
    .collect();
    let used = |drive: &&Drive| drive.health.as_ref().and_then(|health| health.life_used);
    let most = drives.iter().filter(|drive| used(drive).is_some());
    if let Some(drive) = most.max_by_key(used)
        && let Some(used) = used(&drive)
    {
        said.push(match all {
            1 => format!("it has used {used} percent of its life"),
            _ => format!(
                "the most worn, {}, has used {used} percent of its life",
                name(drive)
            ),
        });
    }
    said
}

/// In the units that drives are sold by.
#[expect(clippy::cast_precision_loss, reason = "a rounded figure is shown")]
fn size(bytes: u64) -> String {
    const GIGABYTE: f64 = 1e9;
    const TERABYTE: f64 = 1e12;
    let bytes = bytes as f64;
    // From here on it would be shown as 1000 GB.
    if bytes >= TERABYTE - GIGABYTE / 2.0 {
        format!("{:.1} TB", bytes / TERABYTE)
    } else {
        format!("{:.0} GB", bytes / GIGABYTE)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Spare;

    fn drive(health: Option<Health>) -> Drive {
        Drive {
            model: "Orbit SSD".into(),
            bytes: 1_024_209_543_168,
            folders: Vec::new(),
            health,
        }
    }

    fn worn(used: u32) -> Drive {
        drive(Some(Health {
            life_used: Some(used),
            ..Health::default()
        }))
    }

    fn degrees(celsius: f64) -> String {
        format!("{celsius:.0} °C")
    }

    #[test]
    fn a_line_holds_what_the_drive_tells_and_nothing_twice() {
        let mut health = Health {
            life_used: Some(61),
            spare: Some(Spare {
                left: 100,
                least: 10,
            }),
            flaws: Some(Flaws::MediaErrors(0)),
            celsius: Some(41.85),
            hours: Some(5_000),
            written: Some(212_300_000_000_000),
            ..Health::default()
        };
        assert_eq!(
            line(&drive(Some(health.clone())), "Home disk", degrees),
            "Home disk (Orbit SSD, 1.0 TB): reports no problem, 61% of its life used, 100% of its spare blocks \
             left, no media errors, 42 °C, on for 5000 hours, 212.3 TB written."
        );
        health.life_used = Some(93);
        health.spare = Some(Spare { left: 9, least: 10 });
        health.flaws = Some(Flaws::MediaErrors(1));
        health.critical = vec![Critical::Unreliable];
        health.missing = Some(Missing::Late);
        assert_eq!(
            line(&drive(Some(health)), "Home disk", degrees),
            "Home disk (Orbit SSD, 1.0 TB): warns that it has become unreliable, has only 9 percent of its spare \
             blocks left, has 1 media error, has used 93 percent of its life, 42 °C, on for 5000 hours, \
             212.3 TB written, not all of its figures came."
        );
    }

    #[test]
    fn a_drive_that_tells_nothing_is_not_called_healthy() {
        let mut silent = drive(None);
        silent.model = String::new();
        silent.bytes = 31_900_000_000;
        assert_eq!(
            line(&silent, "Drive", degrees),
            "Drive (32 GB): tells nothing about its health."
        );
        assert_eq!(
            summary(&[silent], |_| "x".into()),
            ["the drive tells nothing about its health"]
        );
        let unknown = line(&drive(Some(Health::default())), "Drive", degrees);
        assert!(unknown.contains("how much of its life is used is not known"));
    }

    #[test]
    fn the_drives_are_summed_up_with_the_most_worn_one() {
        let name = |_: &Drive| "the home disk".to_owned();
        let all = [worn(1), worn(61), worn(5)];
        assert_eq!(
            summary(&all, name),
            [
                "all 3 drives report no problem",
                "the most worn, the home disk, has used 61 percent of its life"
            ]
        );
        let mixed = [worn(95), worn(61), worn(5), drive(None)];
        assert_eq!(
            summary(&mixed, name)[..3],
            [
                "1 of 4 drives needs a look",
                "2 of 4 drives report no problem",
                "1 of 4 drives tells nothing about its health"
            ]
        );
        assert_eq!(
            summary(&[worn(3)], name),
            [
                "the drive reports no problem",
                "it has used 3 percent of its life"
            ]
        );
        assert_eq!(summary(&[], name), [NO_DRIVES]);
    }

    #[test]
    fn sizes_are_those_that_drives_are_sold_by() {
        assert_eq!(size(500_107_862_016), "500 GB");
        assert_eq!(size(999_600_000_000), "1.0 TB");
        assert_eq!(size(4_000_787_030_016), "4.0 TB");
    }
}
