//! Which signals this program was started to ignore. They stay ignored: `nohup` has it ignore a
//! closed terminal, and a script has a job behind it ignore Ctrl+C.

use std::{
    fs, io,
    sync::{Arc, atomic::AtomicBool},
};

use signal_hook::{
    consts::{SIGHUP, SIGINT, SIGTERM},
    flag,
};

/// Becomes true with Ctrl+C, a closed terminal or a stop of the service, which from now on do not end
/// this program.
///
/// # Errors
///
/// The signals cannot be taken.
pub fn stop() -> io::Result<Arc<AtomicBool>> {
    let stopped = Arc::default();
    for signal in heard(&[SIGINT, SIGTERM, SIGHUP]) {
        flag::register(signal, Arc::clone(&stopped))?;
    }
    Ok(stopped)
}

/// Those of `signals` that are not ignored.
pub fn heard(signals: &[i32]) -> impl Iterator<Item = i32> {
    let status = fs::read_to_string("/proc/self/status").unwrap_or_default();
    let ignored = ignored(&status);
    signals
        .iter()
        .copied()
        .filter(move |signal| ignored & (1 << (signal - 1)) == 0)
}

/// The signals a program ignores, one bit each, from what the kernel says of it.
fn ignored(status: &str) -> u64 {
    let line = status.lines().find_map(|line| line.strip_prefix("SigIgn:"));
    let mask = line.and_then(|mask| u64::from_str_radix(mask.trim(), 16).ok());
    mask.unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_kernel_says_which_signals_are_ignored() {
        let status = "Name:\tjarvis-ctl\nSigBlk:\t0000000000000002\nSigIgn:\t0000000000001003\n";
        assert_eq!(ignored(status), 1 | 1 << 1 | 1 << 12);
        assert_eq!(ignored(""), 0);
    }
}
