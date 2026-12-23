//! Whether a call may still begin something that stays behind.

use std::time::Duration;

use jarvis_system::until::Until;

pub struct Going<'a> {
    until: Until,
    is_stopped: &'a dyn Fn() -> bool,
}

/// Why it may not.
pub enum Over {
    /// Nobody wants it any more.
    Stopped,
    Late,
}

impl<'a> Going<'a> {
    pub fn new(until: Until, is_stopped: &'a dyn Fn() -> bool) -> Self {
        Self { until, is_stopped }
    }

    pub fn on(&self) -> Result<(), Over> {
        if self.is_stopped() {
            return Err(Over::Stopped);
        }
        if self.until.is_over() {
            return Err(Over::Late);
        }
        Ok(())
    }

    pub fn is_stopped(&self) -> bool {
        (self.is_stopped)()
    }

    /// How long it has.
    pub fn left(&self) -> Duration {
        self.until.left()
    }
}
