//! Until when something may still be done for a caller.

use rustix::time::{ClockId, clock_gettime};
use serde::Deserialize;

/// In seconds of the clock that runs on while this program is stopped or the PC sleeps. The caller's
/// is the same one, so the time that a call waited to be read counts. The default is too late.
#[derive(Clone, Copy, Debug, Default, Deserialize)]
pub struct Until(pub f64);

impl Until {
    #[expect(clippy::cast_precision_loss, reason = "no clock runs that long")]
    pub fn now() -> f64 {
        let now = clock_gettime(ClockId::Boottime);
        now.tv_sec as f64 + now.tv_nsec as f64 / 1e9
    }

    pub fn is_over(self) -> bool {
        Self::now() >= self.0
    }
}
