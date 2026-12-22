//! What goes to the log: what the system did not let Jarvis do with a file, by kind. Never a path,
//! a pattern or a text.

use std::{fmt::Display, io};

use jarvis_program::{
    log::{Level, Outcome},
    request,
};

/// The system refused `what`, for `why`.
pub fn failed(what: &'static str, why: impl Display) {
    request::event(
        Level::Warning,
        "files.failed",
        "A file or folder could not be used",
    )
    .code("what", what)
    .outcome(Outcome::Failed)
    .error(why)
    .write();
}

/// The same for an error of the system's, which is not shown in its own words.
pub fn error(what: &'static str, error: impl Into<io::Error>) {
    failed(what, format!("{:?}", error.into().kind()));
}
