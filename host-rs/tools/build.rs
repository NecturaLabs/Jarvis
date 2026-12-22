//! Names the sources this program is built from.

use std::path::Path;

use jarvis_program::build::{HOST, name_sources};

fn main() -> std::io::Result<()> {
    name_sources(&Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."), &HOST)
}
