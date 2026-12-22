//! Paths as Python's `PurePosixPath` reads them.

/// Its parts, without empty ones and `.`. A path from the root begins with `/`, or `//` for exactly
/// two slashes.
pub fn parts(path: &str) -> Vec<&str> {
    let slashes = path.len() - path.trim_start_matches('/').len();
    let root = match slashes {
        0 => None,
        2 => Some("//"),
        _ => Some("/"),
    };
    let names = path.split('/').filter(|part| !matches!(*part, "" | "."));
    root.into_iter().chain(names).collect()
}

/// The last part, or nothing for a path without a name.
pub fn last(path: &str) -> &str {
    path.rsplit('/')
        .find(|part| !matches!(*part, "" | "."))
        .unwrap_or_default()
}
