//! Answers each line, a call as Python tells it, with a line that says whether it runs. For the random
//! comparison with Python (`tests/rust_gate.py`). A line `["changes", {…}]` is a case of a web chat instead. At the end it says how long the decisions took.

use std::{
    io::{BufRead as _, Write as _},
    time::{Duration, Instant},
};

use jarvis_gate::{Call, wire};
use serde_json::Value;

#[path = "../tests/driver/mod.rs"]
mod driver;

/// The answer about a case of a web chat.
fn chat(group: &str, case: &Value) -> Value {
    match group {
        "changes" => driver::change(case),
        "checks" => driver::check(case),
        _ => driver::instruction(case),
    }
}

fn main() -> std::io::Result<()> {
    let mut out = std::io::BufWriter::new(std::io::stdout().lock());
    let (mut decided, mut longest, mut calls) = (Duration::ZERO, Duration::ZERO, 0_u32);
    for line in std::io::stdin().lock().lines() {
        let line = line?;
        if line.is_empty() {
            out.flush()?;
            continue;
        }
        let answer = match serde_json::from_str::<Value>(&line) {
            Ok(Value::Array(asked)) => chat(asked[0].as_str().unwrap_or_default(), &asked[1]),
            Ok(asked) => {
                if let Ok(call) = serde_json::from_value::<Call>(asked.clone()) {
                    let began = Instant::now();
                    std::hint::black_box(jarvis_gate::decide(&call, b""));
                    let took = began.elapsed();
                    (decided, longest, calls) = (decided + took, longest.max(took), calls + 1);
                }
                wire::said(&wire::answer(asked, b""))
            }
            Err(_) => wire::said(&jarvis_gate::Decision::unanswered()),
        };
        writeln!(out, "{answer}")?;
    }
    let each = decided.as_secs_f64() * 1e6 / f64::from(calls.max(1));
    eprintln!("{calls} decisions, {each:.1} µs each, the longest {longest:.1?}");
    out.flush()
}
