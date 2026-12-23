//! Pictures that a window of the chat shows (`PictureCache` of `jarvis/pictures.py`): each one file by
//! what is in it, only the newest of them, and nobody's but the user's.

use std::{
    fs::{self, DirBuilder, File, OpenOptions},
    io::{self, Write as _},
    os::unix::fs::{DirBuilderExt as _, OpenOptionsExt as _},
    path::{Path, PathBuf},
    time::SystemTime,
};

use jarvis_pictures::{PICTURE, Picture};
use jarvis_records::bytes;
use jarvis_services::Place;
use rustix::fs::OFlags;

const MOST: usize = PICTURE.at("shown_kept").whole();
/// The bytes of a picture's digest that name it.
const NAMED: usize = 12;

/// Where they are, as `jarvis/paths.py` has it.
pub fn folder(place: &Place) -> PathBuf {
    Path::new(&place.state).join("chat-pictures")
}

fn is_one(path: &Path) -> bool {
    path.extension()
        .is_some_and(|it| it == "png" || it == "jpg")
}

/// Keeps a picture and drops the oldest ones.
pub fn keep(folder: &Path, picture: &Picture) -> io::Result<PathBuf> {
    let mut made = DirBuilder::new();
    made.recursive(true).mode(0o700).create(folder)?;
    let ending = if picture.mime == "image/jpeg" {
        "jpg"
    } else {
        "png"
    };
    let name = bytes::hex(&bytes::sha256(&picture.bytes)[..NAMED]);
    let path = folder.join(format!("{name}.{ending}"));
    if path.is_file() {
        File::open(&path)?.set_modified(SystemTime::now())?;
    } else {
        let part = path.with_extension("part");
        let mut file = OpenOptions::new();
        file.write(true).create(true).truncate(true).mode(0o600);
        file.custom_flags(OFlags::NOFOLLOW.bits().cast_signed());
        file.open(&part)?.write_all(&picture.bytes)?;
        fs::rename(&part, &path)?;
    }
    let files = fs::read_dir(folder)?.flatten();
    let files = files.filter_map(|entry| {
        let about = entry.metadata().ok().filter(fs::Metadata::is_file)?;
        Some((about.modified().ok()?, entry.path()))
    });
    let mut kept: Vec<_> = files.filter(|(_, path)| is_one(path)).collect();
    kept.sort_unstable();
    for (_, old) in &kept[..kept.len().saturating_sub(MOST)] {
        let _ = fs::remove_file(old);
    }
    Ok(path)
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::PermissionsExt as _;

    use super::*;

    #[test]
    fn a_picture_is_kept_once_for_the_user_alone_and_not_for_ever() {
        let folder = tempfile::tempdir().unwrap();
        let folder = folder.path().join("shown");
        let of = |byte: u8| Picture {
            mime: "image/png",
            bytes: vec![byte],
            width: 1,
            height: 1,
        };
        let path = keep(&folder, &of(0)).unwrap();
        let mode = |path: &Path| fs::metadata(path).unwrap().permissions().mode() & 0o777;
        assert_eq!((mode(&folder), mode(&path)), (0o700, 0o600));
        let is_old =
            |path: &Path| fs::metadata(path).unwrap().modified().unwrap() == SystemTime::UNIX_EPOCH;
        let age = |path: &Path| {
            let file = File::open(path).unwrap();
            file.set_modified(SystemTime::UNIX_EPOCH).unwrap();
        };
        age(&path);
        assert_eq!(keep(&folder, &of(0)).unwrap(), path);
        assert!(!is_old(&path));
        age(&path);
        for byte in 1..=u8::try_from(MOST).unwrap() {
            assert!(keep(&folder, &of(byte)).unwrap().is_file());
        }
        assert!(!path.exists());
        assert_eq!(fs::read_dir(&folder).unwrap().count(), MOST);
    }
}
