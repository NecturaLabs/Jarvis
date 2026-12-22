//! Writes the page of a report given as JSON on the standard input. For looking at a change of the design.

use std::io::{Read as _, stdin};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut given = String::new();
    stdin().read_to_string(&mut given)?;
    let page = jarvis_reports::create(serde_json::from_str(&given)?).map_err(|wrong| wrong.0)?;
    print!("{page}");
    Ok(())
}
