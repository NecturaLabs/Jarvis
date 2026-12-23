//! For tests: a store of their own.

use std::{path::PathBuf, time::Duration};

use rusqlite::Connection;

use crate::{Db, token, words::Patterns};

/// The patterns of the contract.
pub fn patterns() -> Patterns {
    let written = include_str!("../../../contracts/patterns.json");
    let written: crate::words::Written = serde_json::from_str(written).unwrap();
    written.try_into().unwrap()
}

/// A file of its own with these tables, deleted at the end.
pub struct Kept(pub PathBuf);

impl Kept {
    pub fn new(schema: &str) -> Self {
        let name = format!("jarvis-web-{}.sqlite3", token().unwrap());
        let file = std::env::temp_dir().join(name);
        let db = Connection::open(&file).unwrap();
        db.pragma_update(None, "journal_mode", "WAL").unwrap();
        db.execute_batch(schema).unwrap();
        Self(file)
    }

    pub fn db(&self) -> Db {
        Db::new(self.0.clone(), Duration::from_secs(5))
    }
}

impl Drop for Kept {
    fn drop(&mut self) {
        for end in ["", "-wal", "-shm"] {
            let mut name = self.0.clone().into_os_string();
            name.push(end);
            let _ = std::fs::remove_file(name);
        }
    }
}
