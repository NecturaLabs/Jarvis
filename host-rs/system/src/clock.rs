//! A point in time that this program and its caller read alike.

use rustix::time::{ClockId, clock_gettime};
use serde::Deserialize;

/// Until when something may be done, after which nobody waits for it any more. In seconds of the clock
/// that runs on while this program is stopped or the PC sleeps. The caller's is the same one, so the
/// time that a call waited to be read counts. By default it is over.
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
