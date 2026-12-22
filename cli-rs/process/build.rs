//! Names the sources this program is built from, so that the host can tell an old build.

use std::path::Path;

use jarvis_program::build::{ENGINE, name_sources};

fn main() -> std::io::Result<()> {
    name_sources(
        &Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."),
        &ENGINE,
    )
}
