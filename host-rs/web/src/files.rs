//! The page's files, read from disk when asked for.
//!
//! Everyone reading a file at the same time shares one copy of it, so a client that asks many
//! times and takes nothing costs no more than one that asks once.

use std::{
    collections::HashMap,
    fs::{self, Metadata},
    io,
    os::unix::fs::MetadataExt,
    path::PathBuf,
    sync::{Arc, Mutex, PoisonError, Weak},
};

use bytes::Bytes;

/// Which file, and which state of it: an update replaces or rewrites a file under the same name.
type State = (u64, u64, i64, i64);

struct Content(Arc<Vec<u8>>);

impl AsRef<[u8]> for Content {
    fn as_ref(&self) -> &[u8] {
        &self.0
    }
}

struct File {
    path: PathBuf,
    kind: String,
    /// What was read last, for as long as someone still reads it.
    kept: Mutex<(State, Weak<Vec<u8>>)>,
}

pub struct Files(HashMap<String, Arc<File>>);

impl Files {
    /// Takes the files by address, each with its type.
    pub fn new(files: HashMap<String, (PathBuf, String)>) -> Self {
        let files = files.into_iter().map(|(address, (path, kind))| {
            let kept = Mutex::default();
            (address, Arc::new(File { path, kind, kept }))
        });
        Self(files.collect())
    }

    pub fn has(&self, address: &str) -> bool {
        self.0.contains_key(address)
    }

    /// The type and the content of the file at `address`, as it is on disk now.
    pub async fn read(&self, address: &str) -> io::Result<(&str, Bytes)> {
        let file = self.0.get(address).ok_or(io::ErrorKind::NotFound)?;
        let read = Arc::clone(file);
        let content = tokio::task::spawn_blocking(move || read.read()).await??;
        Ok((&file.kind, Bytes::from_owner(Content(content))))
    }
}

impl File {
    fn read(&self) -> io::Result<Arc<Vec<u8>>> {
        let state = state(&fs::metadata(&self.path)?);
        // Held while reading, so that many who come at once wait for one copy.
        let mut kept = self.kept.lock().unwrap_or_else(PoisonError::into_inner);
        if kept.0 == state
            && let Some(content) = kept.1.upgrade()
        {
            return Ok(content);
        }
        let content = Arc::new(fs::read(&self.path)?);
        *kept = (state, Arc::downgrade(&content));
        Ok(content)
    }
}

fn state(file: &Metadata) -> State {
    (file.ino(), file.size(), file.ctime(), file.ctime_nsec())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn readers_share_a_copy_until_the_file_changes_or_the_last_is_done() {
        let path = std::env::temp_dir().join(format!("jarvis-web-files-{}", std::process::id()));
        fs::write(&path, "one").unwrap();
        let named = ("/a".to_owned(), (path.clone(), "text/plain".to_owned()));
        let files = Files::new(HashMap::from([named]));
        let (kind, first) = files.read("/a").await.unwrap();
        let (_, second) = files.read("/a").await.unwrap();
        assert_eq!((kind, first.as_ref()), ("text/plain", b"one".as_slice()));
        assert_eq!(first.as_ptr(), second.as_ptr());
        fs::write(&path, "three").unwrap();
        let (_, changed) = files.read("/a").await.unwrap();
        assert_eq!(
            (first.as_ref(), changed.as_ref()),
            (&b"one"[..], &b"three"[..])
        );
        drop((first, second, changed));
        assert!(files.0["/a"].kept.lock().unwrap().1.upgrade().is_none());
        fs::remove_file(&path).unwrap();
        assert!(files.read("/a").await.is_err());
        assert!(files.read("/b").await.is_err());
        assert!(files.has("/a") && !files.has("/b"));
    }
}
