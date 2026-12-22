//! `jarvis-tools match`, the process that a search with a regular expression starts.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    path::Path,
    process::{Command, Stdio},
    time::{Duration, Instant},
};

use jarvis_system::scope::Stop;
use jarvis_tools_pc::apart::{Apart, COMMAND, Limit};

const PROGRAM: &str = env!("CARGO_BIN_EXE_jarvis-tools");

fn start(pattern: &str, seconds: f64, stop: &Stop) -> (Apart, Instant) {
    let until = Instant::now() + Duration::from_secs(20); // it may take a while to start
    let apart = Apart::start(Path::new(PROGRAM), pattern, false, Limit { until, stop });
    let until = Instant::now() + Duration::from_secs_f64(seconds);
    (apart.unwrap().unwrap(), until)
}

#[test]
fn an_expression_that_never_ends_is_ended() {
    let stop = Stop::default();
    // None of them takes a step back, or too few of them to be noticed.
    for pattern in [
        "(?:(?=)){4294967294}",
        "(?:(?=)){40000000}z",
        "(?=a)((((a?){20}){20}){20}){20}b",
    ] {
        let (mut apart, until) = start(pattern, 0.5, &stop);
        let began = Instant::now();
        let limit = Limit { until, stop: &stop };
        assert!(apart.matching(vec!["a".repeat(600)], 1, limit).is_err());
        drop(apart); // waits for its end
        assert!(began.elapsed() < Duration::from_secs(5), "{pattern}");
    }
}

#[test]
fn a_search_that_is_stopped_does_not_wait() {
    let stop = Stop::default();
    let (mut apart, until) = start("(?:(?=)){4294967294}", 60.0, &stop);
    stop.set();
    let began = Instant::now();
    let limit = Limit { until, stop: &stop };
    assert!(apart.matching(vec!["a".into()], 1, limit).is_err());
    assert!(began.elapsed() < Duration::from_secs(5));
}

#[test]
fn each_file_gets_its_own_answer() {
    let stop = Stop::default();
    let (mut apart, until) = start("mi[lm]k", 20.0, &stop);
    let limit = Limit { until, stop: &stop };
    let long = "\u{e9}".repeat(100_000); // more than a pipe holds
    let lines = [&*long, "\u{e9}t\u{e9} milk", "tea", "mimk", "milk"].map(String::from);
    let found = apart.matching(lines.to_vec(), 2, limit).unwrap();
    assert_eq!((found.hits, found.too_slow), (vec![(1, 4), (3, 0)], 0));
    let found = apart.matching(vec!["tea".into()], 2, limit).unwrap();
    assert!(found.hits.is_empty());
}

#[test]
fn it_ends_when_nobody_asks_any_more() {
    let mut program = Command::new(PROGRAM);
    program.arg(COMMAND).stdin(Stdio::null());
    assert!(program.status().unwrap().success());
}
