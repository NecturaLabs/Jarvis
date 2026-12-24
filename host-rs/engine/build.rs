//! Names the sources this program is built from.

use jarvis_program::build::{HOST, name_sources};

fn main() -> std::io::Result<()> {
    name_sources(&HOST)
}
