//! Until when a call may still change something.

use std::time::Duration;

use rustix::time::{ClockId, clock_gettime};
use serde::{Deserialize, Serialize};

/// In seconds of the clock that runs on while this program is stopped or the PC sleeps. The caller's
/// is the same one, so the time that a call waited to be read counts. Without one it is too late.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize)]
pub struct Until(f64);

impl Until {
    pub fn after(time: Duration) -> Self {
        Self(Self::now() + time.as_secs_f64())
    }

    #[expect(clippy::cast_precision_loss, reason = "no clock runs that long")]
    fn now() -> f64 {
        let now = clock_gettime(ClockId::Boottime);
        now.tv_sec as f64 + now.tv_nsec as f64 / 1e9
    }

    pub fn is_over(self) -> bool {
        Self::now() >= self.0
    }

    /// How long that is from now.
    pub fn left(self) -> Duration {
        Duration::try_from_secs_f64(self.0 - Self::now()).unwrap_or_default()
    }
}
