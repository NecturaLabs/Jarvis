//! The games installed through Steam, read from its own library files.
//!
//! Steam names its library folders in `steamapps/libraryfolders.vdf` and writes one
//! `appmanifest_<id>.acf` for each app into the `steamapps` of its library, both in Valve's `KeyValues`.

use std::{
    collections::{BTreeMap, HashMap, HashSet},
    fs,
    path::{Path, PathBuf},
    sync::LazyLock,
};

use jarvis_tools_web::text::{cut, one_line};
use regex::Regex;

use crate::{
    entries::Program,
    facts::{FACTS, expression},
    files::small,
};

/// The bit of `StateFlags` that Steam sets once an app is whole.
const INSTALLED: i64 = 4;
const APPS: &str = "steamapps";

// `\s` of Python also takes the four separator controls.
static PAIR: LazyLock<Regex> = LazyLock::new(|| {
    expression(r#"(?m)^[\s\x1c-\x1f]*"([^"\n]+)"[\s\x1c-\x1f]+"([^"\n]*)"[\s\x1c-\x1f]*$"#)
});
static TOOLS: LazyLock<Regex> = LazyLock::new(|| expression(&FACTS.games.tools));

/// Each installed game by its name in small letters. `roots` are the places of Steam's own files.
pub fn games(roots: &[PathBuf]) -> BTreeMap<String, Program> {
    let mut games = BTreeMap::new();
    for library in libraries(roots) {
        for manifest in manifests(&library) {
            if let Some((name, program)) = game(&manifest) {
                games.entry(name).or_insert(program);
                if games.len() >= FACTS.limits.games {
                    return games;
                }
            }
        }
    }
    games
}

fn libraries(roots: &[PathBuf]) -> Vec<PathBuf> {
    let mut seen = HashSet::new();
    let mut libraries = Vec::new();
    for root in roots {
        let listed = read(&root.join(APPS).join("libraryfolders.vdf"));
        let listed = listed.iter().flat_map(|text| pairs(text));
        let listed = listed.filter(|(key, _)| *key == "path");
        let listed = listed.map(|(_, path)| PathBuf::from(path));
        for library in std::iter::once(root.clone()).chain(listed) {
            let real = fs::canonicalize(&library).ok();
            let real = real.filter(|real| library.is_absolute() && real.join(APPS).is_dir());
            if let Some(real) = real.filter(|real| seen.insert(real.clone())) {
                libraries.push(real);
            }
        }
    }
    libraries
}

fn manifests(library: &Path) -> Vec<PathBuf> {
    let entries = fs::read_dir(library.join(APPS)).into_iter().flatten();
    let paths = entries.flatten().filter_map(|entry| {
        let name = entry.file_name();
        let middle = name.to_str()?.strip_prefix("appmanifest_")?;
        middle.strip_suffix(".acf").map(|_| entry.path())
    });
    let mut paths: Vec<_> = paths.collect();
    paths.sort();
    paths
}

/// The game of one manifest. Nothing for a tool of Steam's own, a download that is not done and a file
/// that cannot be read.
fn game(manifest: &Path) -> Option<(String, Program)> {
    let text = read(manifest)?;
    let mut fields = HashMap::new();
    for (key, value) in pairs(&text) {
        fields.entry(key).or_insert(value); // the app's own come before those of a group in it
    }
    let field = |key| fields.get(key).copied().unwrap_or_default();
    let (id, name) = (field("appid"), one_line(field("name")));
    let flags: i64 = match field("StateFlags").trim() {
        "" => return None,
        flags => flags.parse().ok()?,
    };
    if id.is_empty()
        || !id.bytes().all(|byte| byte.is_ascii_digit())
        || name.is_empty()
        || flags & INSTALLED == 0
        || TOOLS.is_match(&name)
    {
        return None;
    }
    let link = format!("{}{id}", FACTS.game_link);
    let program = Program::new(&["steam", &link], format!("^steam_app_{id}$"))?;
    Some((cut(name, FACTS.limits.name).to_lowercase(), program))
}

fn pairs(text: &str) -> impl Iterator<Item = (&str, &str)> {
    let found = PAIR.captures_iter(text);
    found.map(|pair| pair.extract::<2>().1.into())
}

fn read(path: &Path) -> Option<String> {
    String::from_utf8(small(path, FACTS.limits.steam_bytes)?).ok()
}
