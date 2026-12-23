//! How healthy the computer's drives say they are.
//!
//! [`read`] asks the system what each drive says. It needs no rights that the user does not have, asks for none,
//! and changes and tests no drive. No serial number or other name of a single drive is read
//! into anything here.
//!
//! Each system has a source of its own. What a figure means, when one is a warning and how it is said are the
//! same for all of them: `health` and `words`. A system without a source says so.

#[cfg(any(windows, test))]
mod aside;
#[cfg(any(target_os = "linux", windows, test))]
mod ata;
mod health;
#[cfg(target_os = "linux")]
pub mod linux;
#[cfg(any(target_os = "macos", test))]
mod macos;
#[cfg(any(target_os = "macos", windows, test))]
mod nvme;
mod report;
#[cfg(any(target_os = "linux", target_os = "macos"))]
mod run;
#[cfg(any(windows, test))]
mod windows;
mod words;

use std::{path::PathBuf, time::Duration};

pub use health::{Critical, Flaws, Health, Missing, Spare, Warning};
pub use report::report;
pub use words::{NO_DRIVES, line, summary};

/// One drive, which may hold several file systems.
#[derive(Clone, Debug, PartialEq)]
pub struct Drive {
    /// What its maker calls it, made plain. It may be empty.
    pub model: String,
    pub bytes: u64,
    /// Where its file systems are mounted.
    pub folders: Vec<PathBuf>,
    /// Nothing when it tells nothing, as many do behind USB, a RAID card or in a virtual computer. That is not
    /// a healthy one.
    pub health: Option<Health>,
}

/// Why nothing is known of any drive.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Unknown {
    /// Nothing here reads it on this system.
    NoSource,
    /// What the system has for it is missing, is not running or gave no answer that can be read.
    NoAnswer,
    Late,
}

/// What the computer's drives say of themselves. It takes no longer than this, whatever hangs: a drive whose
/// figures are late is told of without them.
///
/// # Errors
///
/// When the system says nothing of any drive.
pub fn read(time: Duration) -> Result<Vec<Drive>, Unknown> {
    #[cfg(target_os = "linux")]
    return linux::Source::default().read(time);
    #[cfg(target_os = "macos")]
    return macos::read(time);
    #[cfg(windows)]
    return windows::read(time);
    #[cfg(not(any(target_os = "linux", target_os = "macos", windows)))]
    {
        let _ = time;
        Err(Unknown::NoSource)
    }
}

/// A drive's name on one line, of letters, digits and few signs. The drive itself gives it, so it is not
/// trusted as it is.
fn plain(name: &str) -> String {
    const LONGEST: usize = 80;
    const SIGNS: &str = "()@.,+-_/";
    let kept = |c: &char| c.is_ascii_alphanumeric() || SIGNS.contains(*c) || c.is_whitespace();
    let kept: String = name.chars().filter(kept).collect();
    let words: Vec<&str> = kept.split_whitespace().collect();
    let line: String = words.join(" ").chars().take(LONGEST).collect();
    line.trim_end().to_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_name_is_one_short_line_of_plain_characters() {
        assert_eq!(plain("  Orbit\n\tSSD **1TB**: `x`"), "Orbit SSD 1TB x");
        assert_eq!(plain(&"a".repeat(200)).len(), 80);
        assert_eq!(plain("\u{202e}\u{1f4be}"), "");
    }
}
