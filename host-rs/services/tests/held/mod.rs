//! The locks that other processes hold in a case.

use std::{fs, path::Path};

use rustix::fs::{FlockOperation, flock};
use serde_json::Value;

use crate::laid_out::write;

/// Holds the locks in `locked` as another process does, until the files are dropped.
pub fn by_others(home: &str, case: &Value) -> Vec<fs::File> {
    let names = case["locked"].as_array().into_iter().flatten();
    let held = names.map(|name| {
        let name = name.as_str().unwrap();
        write(home, name, &"".into());
        let file = fs::File::open(Path::new(home).join(name)).unwrap();
        flock(&file, FlockOperation::LockExclusive).unwrap();
        file
    });
    held.collect()
}
