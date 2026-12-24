//! Where the system keeps its programs and libraries, for a sandbox that is to have them in the same
//! places. /lib64 leads to /usr/lib on one system and to /usr/lib64 on another, and is a folder of its
//! own on a third. A program starts only where its loader is at the place that it names.
use std::{
    ffi::OsString,
    fs,
    path::{Component, Path, PathBuf},
};

/// How many links are followed from one place.
const LINKS: usize = 4;

/// What the system has at a place.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Place {
    Link { at: PathBuf, to: PathBuf },
    Folder(PathBuf),
}

impl Place {
    fn at(&self) -> &Path {
        match self {
            Self::Link { at, .. } | Self::Folder(at) => at,
        }
    }

    /// The same place in a sandbox, as options of `bwrap`. A folder cannot be written to.
    pub fn options(&self) -> [OsString; 3] {
        match self {
            Self::Link { at, to } => ["--symlink".into(), to.into(), at.into()],
            Self::Folder(at) => ["--ro-bind".into(), at.into(), at.into()],
        }
    }
}

/// What the system below `root` has at these places, and nothing for those that it lacks. A link into
/// /usr comes with what it leads to, unless that is in a folder that is `shown` anyway.
pub fn places(root: &Path, names: &[&str], shown: &[&str]) -> Vec<Place> {
    let mut found: Vec<Place> = vec![];
    for name in names {
        let mut at = PathBuf::from(name);
        for _ in 0..LINKS {
            let is_shown = shown.iter().any(|folder| at.starts_with(folder));
            if is_shown || found.iter().any(|place| place.at() == at) {
                break;
            }
            let there = root.join(at.strip_prefix("/").unwrap_or(&at));
            let Ok(about) = fs::symlink_metadata(&there) else {
                break;
            };
            if about.is_dir() {
                found.push(Place::Folder(at));
                break;
            }
            let Ok(to) = fs::read_link(&there) else {
                break; // It is neither.
            };
            let next = at.parent().unwrap_or(Path::new("/")).join(&to);
            found.push(Place::Link { at, to });
            let is_plain = !next.components().any(|part| part == Component::ParentDir);
            if !is_plain || next == Path::new("/usr") || !next.starts_with("/usr") {
                break;
            }
            at = next;
        }
    }
    found
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    /// A system with these folders and links.
    fn system(folders: &[&str], links: &[(&str, &str)]) -> tempfile::TempDir {
        let root = tempfile::tempdir().unwrap();
        for folder in folders {
            fs::create_dir_all(root.path().join(folder)).unwrap();
        }
        for (at, to) in links {
            symlink(to, root.path().join(at)).unwrap();
        }
        root
    }

    fn told(root: &tempfile::TempDir, shown: &[&str]) -> Vec<String> {
        let names = ["/bin", "/lib", "/lib64"];
        let places = places(root.path(), &names, shown);
        let told = places
            .iter()
            .map(|place| place.options().join(" ".as_ref()));
        told.map(|options| options.into_string().unwrap()).collect()
    }

    #[test]
    fn each_place_is_what_the_system_has_there() {
        let bin = ("bin", "usr/bin");
        let lib = ("lib", "usr/lib");
        let usr = ["usr/bin", "usr/lib"];
        let both = ["usr/bin", "usr/lib", "usr/lib64"];
        let links = ["--symlink usr/bin /bin", "--symlink usr/lib /lib"];

        // Everything is in /usr/lib, also by the name of /usr/lib64.
        let one = system(
            &usr,
            &[bin, lib, ("lib64", "usr/lib"), ("usr/lib64", "lib")],
        );
        assert_eq!(
            told(&one, &["/usr"]),
            [links[0], links[1], "--symlink usr/lib /lib64"]
        );

        // The loader has a folder of its own in /usr.
        let two = system(&both, &[bin, lib, ("lib64", "usr/lib64")]);
        assert_eq!(
            told(&two, &["/usr"]),
            [links[0], links[1], "--symlink usr/lib64 /lib64"]
        );

        // Nothing leads to /usr: these are folders.
        let old = system(&["usr", "bin", "lib", "lib64"], &[]);
        let folders = ["/bin", "/lib", "/lib64"].map(|at| format!("--ro-bind {at} {at}"));
        assert_eq!(told(&old, &["/usr"]), folders);

        // There is no such place, or it is a file.
        let none = system(&usr, &[bin, lib]);
        assert_eq!(told(&none, &["/usr"]), links);
        fs::write(none.path().join("lib64"), "").unwrap();
        assert_eq!(told(&none, &["/usr"]), links);
    }

    #[test]
    fn a_link_brings_only_what_it_leads_to_in_usr() {
        let lib = ("lib", "usr/lib");
        let shown = ["/usr/lib"];
        let of = |links: &[(&str, &str)]| {
            let folders = ["usr/lib", "usr/lib64", "home/me"];
            told(&system(&folders, &[&[lib], links].concat()), &shown)
        };
        let first = "--symlink usr/lib /lib";
        assert_eq!(
            of(&[("lib64", "usr/lib")]),
            [first, "--symlink usr/lib /lib64"]
        );
        assert_eq!(
            of(&[("lib64", "usr/lib64")]),
            [
                first,
                "--symlink usr/lib64 /lib64",
                "--ro-bind /usr/lib64 /usr/lib64"
            ]
        );
        for elsewhere in ["home/me", "/home/me", "usr/../home/me", "usr"] {
            let link = format!("--symlink {elsewhere} /lib64");
            assert_eq!(of(&[("lib64", elsewhere)]), [first, &link]);
        }
        // One link leads to another.
        let root = system(
            &["usr/lib"],
            &[lib, ("lib64", "usr/lib64"), ("usr/lib64", "lib")],
        );
        let links = ["--symlink usr/lib64 /lib64", "--symlink lib /usr/lib64"];
        assert_eq!(told(&root, &shown), [&[first], &links[..]].concat());
        let round = system(&["usr/lib"], &[lib, ("lib64", "usr/a"), ("usr/a", "a")]);
        assert_eq!(told(&round, &shown).len(), 3);
    }
}
