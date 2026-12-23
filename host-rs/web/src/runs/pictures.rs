//! The pictures that wait for their message. The Python server takes them in and gives them to the
//! model (`webchat/images.py`).

use std::{path::Path, time::Duration};

/// How long one waits, as `PENDING_AGE_S` there.
const LONGEST: Duration = Duration::from_secs(86_400);

/// Whether each of an account's pictures is there. `root` is the service's state folder.
pub fn are_there(root: &Path, profile: &str, ids: &[String]) -> bool {
    let folder = root.join("uploads").join(profile);
    ids.iter().all(|id| {
        ["png", "jpg"].iter().any(|kind| {
            let file = folder.join(id).with_extension(kind).symlink_metadata();
            file.is_ok_and(|file| {
                let age = file.modified().ok().and_then(|at| at.elapsed().ok());
                file.is_file() && age.is_none_or(|age| age < LONGEST)
            })
        })
    })
}

#[cfg(test)]
mod tests {
    use std::time::SystemTime;

    use super::*;

    #[test]
    fn a_picture_is_there_for_a_day_as_a_file_of_its_own() {
        let root = super::super::files::Scratch::new();
        let folder = root.0.join("uploads").join("p");
        std::fs::create_dir_all(&folder).unwrap();
        let is_there = |id: &str| are_there(&root.0, "p", &["a".to_owned(), id.to_owned()]);
        for name in ["a.png", "b.jpg", "c.png", "d.txt"] {
            std::fs::write(folder.join(name), "x").unwrap();
        }
        let old = std::fs::File::open(folder.join("c.png")).unwrap();
        old.set_modified(SystemTime::now() - LONGEST).unwrap();
        std::os::unix::fs::symlink(folder.join("a.png"), folder.join("e.png")).unwrap();
        assert!(is_there("b"));
        assert!(!["c", "d", "e", "f"].into_iter().any(is_there));
        assert!(are_there(&root.0, "q", &[]));
    }
}
