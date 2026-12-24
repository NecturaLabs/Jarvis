//! Private per-session scratch directories and demand-paged persisted tool outputs.
use crate::{
    digest,
    storage::{Dir, Identity},
    trust,
};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime};

const SCRATCH_IDLE: Duration = Duration::from_secs(86_400);
const MAX_PERSIST_BYTES: usize = 16 * 1024 * 1024;
pub(crate) const TOOL_RESULTS: &str = "tool-results";

fn safe_component(raw: &str, max_len: usize) -> String {
    let cleaned: String = raw
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_'))
        .take(max_len)
        .collect();
    if cleaned.is_empty() {
        digest(raw)[..16].to_owned()
    } else {
        cleaned
    }
}

fn bucket_name() -> String {
    #[cfg(unix)]
    {
        format!("jarvis-{}", rustix::process::geteuid().as_raw())
    }
    #[cfg(not(unix))]
    {
        "jarvis-scratch".to_owned()
    }
}

fn newest_modified(path: &Path, depth: u8) -> Option<SystemTime> {
    let meta = path.symlink_metadata().ok()?;
    let mut latest = meta.modified().ok()?;
    if meta.is_dir()
        && !meta.file_type().is_symlink()
        && depth > 0
        && let Ok(entries) = fs::read_dir(path)
    {
        for entry in entries.flatten().take(256) {
            if let Some(ts) = newest_modified(&entry.path(), depth - 1)
                && ts > latest
            {
                latest = ts;
            }
        }
    }
    Some(latest)
}

fn sweep_stale(parent: &Path, keep: &str) {
    let Some(cutoff) = SystemTime::now().checked_sub(SCRATCH_IDLE) else {
        return;
    };
    let Ok(entries) = fs::read_dir(parent) else {
        return;
    };
    for entry in entries.flatten() {
        let name = entry.file_name();
        if name.to_str() == Some(keep) {
            continue;
        }
        let path = entry.path();
        let Ok(meta) = path.symlink_metadata() else {
            continue;
        };
        if meta.file_type().is_symlink() {
            let _ = fs::remove_file(&path);
            continue;
        }
        let stale = newest_modified(&path, 2).is_some_and(|m| m < cutoff);
        if stale {
            if meta.is_dir() {
                let _ = fs::remove_dir_all(&path);
            } else {
                let _ = fs::remove_file(&path);
            }
        }
    }
}

/// Create and verify `<base>/jarvis-<uid>/<session>/` with private 0700 permissions.
pub(crate) fn bind(base: &Path, session: &str) -> Result<(PathBuf, Identity), String> {
    if !base.is_absolute() || base.to_string_lossy().contains('\0') {
        return Err("Scratch directory must be an absolute path.".into());
    }
    let root = trust::canonical(base)
        .or_else(|_| trust::absolute(base))
        .map_err(|_| "Invalid scratch base directory.")?;
    let bucket = root.join(bucket_name());
    let bucket_dir = Dir::open(&bucket, true).map_err(|_| "Could not open scratch root.")?;
    if !bucket_dir.owned_by_user().unwrap_or(false) {
        return Err("Scratch root has unsafe ownership.".into());
    }
    bucket_dir
        .restrict()
        .map_err(|_| "Could not restrict scratch root.")?;
    let session_name = safe_component(session, 48);
    sweep_stale(&bucket, &session_name);
    let session_path = bucket.join(&session_name);
    let dir = Dir::open(&session_path, true).map_err(|_| "Could not open session scratch.")?;
    if !dir.owned_by_user().unwrap_or(false) {
        return Err("Session scratch has unsafe ownership.".into());
    }
    dir.restrict()
        .map_err(|_| "Could not restrict session scratch.")?;
    let identity = dir
        .identity()
        .map_err(|_| "Could not inspect session scratch.")?;
    Ok((session_path, identity))
}

/// Write a full tool result to `<scratch>/tool-results/<name>.txt` (mode 0600, content-addressed).
pub(crate) fn persist_output(
    scratch: &Path,
    expected: Identity,
    call_id: &str,
    content: &str,
) -> Option<PathBuf> {
    let dir = Dir::open(scratch, false).ok()?;
    if dir.identity().ok()? != expected || !dir.owned_by_user().unwrap_or(false) {
        return None;
    }
    let results_path = scratch.join(TOOL_RESULTS);
    let results_dir = Dir::open(&results_path, true).ok()?;
    if !results_dir.owned_by_user().unwrap_or(false) {
        return None;
    }
    results_dir.restrict().ok()?;
    let bytes = if content.len() > MAX_PERSIST_BYTES {
        &content.as_bytes()[..content.floor_char_boundary(MAX_PERSIST_BYTES)]
    } else {
        content.as_bytes()
    };
    let stem = safe_component(call_id, 32);
    let suffix = &digest(format!("{call_id}:{}:{}", bytes.len(), digest(bytes)))[..12];
    let file_name = format!("{stem}-{suffix}.txt");
    let reuse = results_dir
        .metadata(&file_name)
        .is_ok_and(|info| info.regular && info.single && info.size == bytes.len() as u64);
    if !reuse {
        results_dir.private(&file_name, bytes).ok()?;
    }
    Some(results_path.join(file_name))
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use rustix::fs::{CWD, FileType, Mode, mknodat};

    /// Another process of the user's can lay something at the name that a result will have. The
    /// result is not kept then: it neither goes through that nor waits for it.
    #[test]
    fn a_result_is_never_written_through_what_lies_at_its_name() {
        const WHOLE: &str = "The whole result";
        let base = tempfile::tempdir().unwrap();
        let (scratch, identity) = bind(base.path(), "one").unwrap();
        let saved = |call: &str| persist_output(&scratch, identity, call, WHOLE);
        let other = base.path().join("other.txt");
        fs::write(&other, "Its own words...").unwrap(); // as long as the result
        // The place of a result, with nothing at it any more.
        let place = |call: &str| {
            let path = saved(call).unwrap();
            assert_eq!(fs::read_to_string(&path).unwrap(), WHOLE);
            assert_eq!(saved(call).as_ref(), Some(&path));
            fs::remove_file(&path).unwrap();
            path
        };

        fs::hard_link(&other, place("linked")).unwrap();
        assert_eq!(saved("linked"), None);
        std::os::unix::fs::symlink(&other, place("pointed")).unwrap();
        assert_eq!(saved("pointed"), None);
        let mode = Mode::RUSR | Mode::WUSR;
        mknodat(CWD, place("pipe"), FileType::Fifo, mode, 0).unwrap();
        assert_eq!(saved("pipe"), None);
        assert_eq!(fs::read_to_string(&other).unwrap(), "Its own words...");
    }
}
