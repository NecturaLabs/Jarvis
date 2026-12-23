//! How the programs an update needs are run, which a test does itself.

use std::{path::Path, time::Duration};

/// One program to run to its end.
pub struct Call<'a> {
    /// The program and what it is given.
    pub args: &'a [String],
    /// The folder it runs in.
    pub within: &'a Path,
    /// How long it may take.
    pub most: Duration,
    /// Variables it gets beside its usual ones.
    pub with: &'a [(&'a str, &'a str)],
    /// Whether it gets those alone, with where programs are looked for, and none of the user's.
    pub alone: bool,
    /// Asked twice a second while it runs. It is stopped once this says so.
    pub too_much: Option<&'a dyn Fn() -> bool>,
    /// Whether it may end once it has said more than is kept.
    pub only_start: bool,
    /// The program and its arguments that start this one, with a limit or two for it.
    pub started_by: &'a [String],
}

impl<'a> Call<'a> {
    /// A program that gets the user's variables and no more.
    pub fn of(args: &'a [String], within: &'a Path, most: Duration) -> Self {
        Self {
            args,
            within,
            most,
            with: &[],
            alone: false,
            too_much: None,
            only_start: false,
            started_by: &[],
        }
    }
}

/// A program that was started and ended.
pub struct Ended {
    /// Its exit code.
    pub code: i32,
    pub out: String,
    pub err: String,
}

pub trait Ways {
    /// Runs a program and keeps what it prints.
    ///
    /// # Errors
    ///
    /// It cannot be started or takes too long, in the words people see.
    fn run(&mut self, call: &Call<'_>) -> Result<Ended, String>;

    /// Runs a program that prints for the user, and returns its exit code.
    ///
    /// # Errors
    ///
    /// As [`Ways::run`].
    fn shown(&mut self, call: &Call<'_>) -> Result<i32, String> {
        self.run(call).map(|ended| ended.code)
    }

    /// Whether the user stopped the update. While things are put back nobody does.
    fn stopped(&self) -> bool {
        false
    }

    /// While this is on no Ctrl+C ends a program: things are put back.
    fn undisturbed(&mut self, _on: bool) {}
}
