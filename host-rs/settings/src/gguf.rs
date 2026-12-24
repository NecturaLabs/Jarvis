//! Which kind of model a GGUF file holds, from its head.

use std::{
    fs::{self, File},
    io::Read as _,
    path::Path,
};

/// Only this much of a file is read, so that a huge or a hostile one costs no more. The files seen
/// say it right at their beginning.
const HEAD: u64 = 1 << 20;
const MOST_KEYS: u64 = 64;
const TEXT: u32 = 8;
const LIST: u32 = 9;

/// The `general.architecture` of a checkpoint. `None` when it cannot be read.
pub(crate) fn architecture(path: &Path) -> Option<String> {
    // Opening a named pipe would wait for whoever writes there.
    if !fs::metadata(path).ok()?.is_file() {
        return None;
    }
    let mut head = Vec::new();
    let file = File::open(path).ok()?;
    file.take(HEAD).read_to_end(&mut head).ok()?;
    named(Head(&head))
}

/// What is left of the bytes from the start of a file.
struct Head<'a>(&'a [u8]);

impl<'a> Head<'a> {
    fn take(&mut self, size: u64) -> Option<&'a [u8]> {
        let (taken, left) = self.0.split_at_checked(size.try_into().ok()?)?;
        self.0 = left;
        Some(taken)
    }

    fn short(&mut self) -> Option<u32> {
        Some(u32::from_le_bytes(self.take(4)?.try_into().ok()?))
    }

    fn long(&mut self) -> Option<u64> {
        Some(u64::from_le_bytes(self.take(8)?.try_into().ok()?))
    }

    fn text(&mut self) -> Option<&'a str> {
        let size = self.long()?;
        str::from_utf8(self.take(size)?).ok()
    }

    /// Goes past a value of this kind. Lists nest without recursion, and each step reads something.
    fn skip(&mut self, kind: u32) -> Option<()> {
        let mut ahead = vec![(kind, 1)];
        while let Some((kind, count)) = ahead.pop() {
            let size: u64 = match kind {
                _ if count == 0 => continue,
                0 | 1 | 7 => 1,
                2 | 3 => 2,
                4..=6 => 4,
                10..=12 => 8,
                TEXT => {
                    ahead.push((kind, count - 1));
                    self.text()?;
                    continue;
                }
                LIST => {
                    ahead.push((kind, count - 1));
                    let (inner, items) = (self.short()?, self.long()?);
                    // Each item takes at least a byte.
                    if items > self.0.len() as u64 {
                        return None;
                    }
                    ahead.push((inner, items));
                    continue;
                }
                _ => return None,
            };
            self.take(size.checked_mul(count)?)?;
        }
        Some(())
    }
}

fn named(mut head: Head<'_>) -> Option<String> {
    if head.take(4)? != b"GGUF" {
        return None;
    }
    let (_version, _tensors, keys) = (head.short()?, head.long()?, head.long()?);
    for _ in 0..keys.min(MOST_KEYS) {
        let (key, kind) = (head.text()?, head.short()?);
        if key == "general.architecture" && kind == TEXT {
            return head.text().map(str::to_owned);
        }
        head.skip(kind)?;
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    fn text(text: &str) -> Vec<u8> {
        let size = (text.len() as u64).to_le_bytes();
        [&size[..], text.as_bytes()].concat()
    }

    fn list(kind: u32, count: u64, items: &[u8]) -> Vec<u8> {
        [&kind.to_le_bytes()[..], &count.to_le_bytes(), items].concat()
    }

    /// A file with these values before the one that is looked for.
    fn file(before: &[(u32, Vec<u8>)]) -> Vec<u8> {
        let keys = before.len() as u64 + 1;
        let mut file = [&b"GGUF"[..], &[3, 0, 0, 0], &[0; 8], &keys.to_le_bytes()].concat();
        for (kind, value) in before {
            file.extend(
                [
                    text("general.other"),
                    kind.to_le_bytes().into(),
                    value.clone(),
                ]
                .concat(),
            );
        }
        file.extend(
            [
                text("general.architecture"),
                TEXT.to_le_bytes().into(),
                text("gigaam"),
            ]
            .concat(),
        );
        file
    }

    #[test]
    fn the_kind_is_found_behind_every_other_value() {
        let words = [text("a"), text("b")].concat();
        let nested = [list(TEXT, 2, &words), list(0, 3, &[1, 2, 3])].concat();
        let before = [
            (7, vec![1]),
            (3, vec![0; 2]),
            (6, vec![0; 4]),
            (12, vec![0; 8]),
            (TEXT, text("words")),
            (LIST, list(LIST, 2, &nested)),
            (LIST, list(TEXT, 0, &[])),
        ];
        assert_eq!(named(Head(&file(&before))).as_deref(), Some("gigaam"));
        assert_eq!(named(Head(&file(&[]))).as_deref(), Some("gigaam"));
    }

    #[test]
    fn a_file_that_is_no_checkpoint_says_nothing() {
        let whole = file(&[]);
        for wrong in [
            Vec::new(),
            b"GGML".to_vec(),
            whole[..whole.len() - 1].to_vec(),
            file(&[(13, Vec::new())]),
            file(&[(LIST, list(0, u64::MAX, &[]))]),
            file(&[(LIST, list(12, 9, &[0; 9]))]),
            file(&vec![(7, vec![1]); 64]),
        ] {
            assert_eq!(named(Head(&wrong)), None);
        }
        assert_eq!(architecture(Path::new("/dev/null")), None);
        assert_eq!(architecture(Path::new("/nonexistent")), None);
    }
}
