//! Whether a request can go on from a checkpoint: `clean_engine_checkpoint` of `webchat/wire.py` in
//! Rust, and what `webchat/run_meta.py` asks of the one it reads.

use std::io;

use jarvis_contracts::LIMITS;
use serde_json::{Value, json};

use super::{super::transcript::is_flat, CHECKPOINT, Object};

/// In characters, as JSON. The engine's own part is at most 32 MiB.
const LARGEST: usize = 48 * 1024 * 1024;
/// How deep what this server noted itself may go.
const DEEPEST: usize = 12;
/// As many as one server takes, before a restart and after it.
const MOST_STEERS: usize = 2 * LIMITS.at("run").at("steers").whole();
/// With the lines for its files.
const LONGEST_STEER: usize = LIMITS.at("run").at("words").whole();

/// Whether this is one of the request that this server kept, and whole. What else it lacks is read as
/// nothing, as an older one has less. The engine checks its own part again.
pub fn is_whole(checkpoint: &Object, request: &str) -> bool {
    let of = |name: &str| checkpoint.get(name).unwrap_or(&Value::Null);
    let is_steer = |it: &Value| {
        it.as_str()
            .is_some_and(|it| it.chars().count() <= LONGEST_STEER)
    };
    let (state, work, provenance) = (of("state"), checkpoint.get("work"), of("provenance"));
    of("version") == CHECKPOINT
        && of("run") == request
        && (state.is_null() || state.is_object())
        && (of("finished").as_object()).is_some_and(|it| it.values().all(Value::is_object))
        && (of("steers").as_array())
            .is_some_and(|it| it.len() <= MOST_STEERS && it.iter().all(is_steer))
        && provenance.is_object()
        && work.is_none_or(Value::is_object)
        && is_flat(&json!([provenance, work]), DEEPEST)
        && fits(checkpoint)
}

/// Whether a request could go on from a checkpoint of this size.
pub fn fits(checkpoint: &Object) -> bool {
    /// The room that is left, in characters. Nothing is written beyond it.
    struct Room(usize);
    impl io::Write for Room {
        fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
            let begun = bytes.iter().filter(|byte| **byte & 0xC0 != 0x80).count();
            self.0 = self
                .0
                .checked_sub(begun)
                .ok_or(io::ErrorKind::StorageFull)?;
            Ok(bytes.len())
        }
        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }
    serde_json::to_writer(Room(LARGEST), checkpoint).is_ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_checkpoint_fits_by_its_characters_and_not_its_bytes() {
        let of = |text: String| Object::from_iter([("state".to_owned(), text.into())]);
        let around = r#"{"state":""}"#.len();
        assert!(fits(&of("\u{5d9}".repeat(LARGEST - around))));
        assert!(!fits(&of("a".repeat(LARGEST - around + 1))));
    }
}
