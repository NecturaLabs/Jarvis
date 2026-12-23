//! What the user's settings keep from Jarvis (`files.deny`), as `boundary.py` of the host reads it.
use crate::{Error, find::names};
use regex::Regex;
use std::path::{Component, Path, PathBuf};
use unicode_normalization::UnicodeNormalization;

/// An accent is stored with its letter or apart from it, and both look the same.
/// Windows takes both `/` and `\` between folders.
fn one_form(name: &str) -> String {
    let name = name.nfc();
    if cfg!(windows) {
        name.map(|c| if c == '\\' { '/' } else { c }).collect()
    } else {
        name.collect()
    }
}

#[derive(Default)]
pub struct Shut {
    /// Matched with each folder and file name on the way, in any case.
    names: Vec<Regex>,
    /// Absolute paths by how many parts they have. What lies inside them is shut as well.
    paths: Vec<(usize, Regex)>,
}

impl Shut {
    pub fn new(names_shut: &[String], paths_shut: &[String]) -> Result<Self, String> {
        let words = |e: Error| e.text;
        let paths = paths_shut.iter().map(|path| {
            let depth = Path::new(path).components().count();
            Ok((depth, names(&one_form(path), false).map_err(words)?))
        });
        Ok(Self {
            names: (names_shut.iter())
                .map(|name| names(&one_form(name), true).map_err(words))
                .collect::<Result<_, _>>()?,
            paths: paths.collect::<Result<_, String>>()?,
        })
    }

    pub(crate) fn holds(&self, root: &Path, path: &Path) -> bool {
        let below = path.strip_prefix(root).unwrap_or(path);
        let named = |part: Component| {
            let name = one_form(&part.as_os_str().to_string_lossy());
            self.names.iter().any(|shut| shut.is_match(&name))
        };
        below.components().any(named)
            || self.paths.iter().any(|(depth, shut)| {
                let start: PathBuf = path.components().take(*depth).collect();
                start.components().count() == *depth
                    && shut.is_match(&one_form(&start.to_string_lossy()))
            })
    }
}
