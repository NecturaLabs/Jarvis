//! Which accounts accepted the terms of use in force.

use rusqlite::params;

use super::{Db, now};

pub struct Consent {
    pub db: Db,
    /// The terms in force, by their date.
    pub version: String,
}

impl Consent {
    pub fn accepted(&self, profile: &str) -> anyhow::Result<bool> {
        self.db.read(|db| {
            db.prepare_cached("SELECT 1 FROM consent WHERE profile = ? AND version = ?")?
                .exists([profile, &self.version])
        })
    }

    pub fn accept(&self, profile: &str) -> anyhow::Result<()> {
        self.db.change(|db| {
            db.execute(
                "INSERT INTO consent VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                params![profile, self.version, now()],
            )
        })?;
        Ok(())
    }
}
