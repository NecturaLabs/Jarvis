//! What goes to the log: jobs that failed, by kind and code. Never an address, a name or what a
//! program said.

use std::fmt::Display;

use jarvis_program::{
    log::{Level, Outcome},
    request,
};
use jarvis_system::scope::{Ran, Trouble};

/// A sandboxed program came to an end: `what` it was for, and why it failed if that is known.
pub fn ran(what: &'static str, ran: &Result<Ran, Trouble>, why: Option<&'static str>) {
    let failed = |outcome| {
        let line = request::event(
            Level::Warning,
            "media.job.failed",
            "A program that gets or reads a video failed",
        );
        line.code("what", what).outcome(outcome)
    };
    let ended = match ran {
        Err(Trouble::NotStarted(kind)) => {
            return failed(Outcome::Failed).error(kind_code(*kind)).write();
        }
        Err(Trouble::Stopped { ended }) => *ended,
        Ok(ran) => {
            let mut line = match ran.status {
                Some(0) => None,
                None => Some(failed(Outcome::Timeout)),
                Some(status) => {
                    let name = if status < 0 { "signal" } else { "status" };
                    Some(failed(Outcome::Failed).count(name, status.unsigned_abs().into()))
                }
            };
            if let Some(why) = why {
                line = line.map(|line| line.code("reason", why));
            }
            if let Some(line) = line {
                line.write();
            }
            ran.ended
        }
    };
    if !ended {
        let left = "What a program for a video started may still run";
        request::event(Level::Warning, "media.job.left", left)
            .code("what", what)
            .write();
    }
}

/// A video was got, but nothing came of it.
pub fn lost(error: impl Display) {
    request::event(
        Level::Warning,
        "media.download.lost",
        "A video was downloaded, but could not be kept",
    )
    .outcome(Outcome::Failed)
    .error(error)
    .write();
}

pub fn kind_code(kind: std::io::ErrorKind) -> String {
    format!("{kind:?}")
}
