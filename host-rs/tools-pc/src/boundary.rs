//! Where Jarvis may read and write files, and what it never touches.
//!
//! Every path is followed through its links before it is judged, so that no link leads out of the
//! folders that are open, or to a secret. Python works the folders out once, when Jarvis starts, and
//! sends them. Opening what was judged, without following a link, is `files.rs`'s.

use std::{
    fs,
    path::{Path, PathBuf},
    sync::LazyLock,
};

use jarvis_tools_web::text::is_space;
use serde::{Deserialize, Deserializer, Serialize};
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

use crate::{
    facts::{FILES, refused},
    failed::Failed,
    names::{Pattern, folded, one_form, text},
    path::{parts, plain, real},
};

pub use crate::facts::Opened;

/// Where a sandbox finds the results that were too long for the model, below the scratch folder.
const RESULTS: &str = "/tmp/tool-results/";
/// The scratch folder of the workspace.
const SCRATCH: &str = ".tmp";

static SECRET: LazyLock<Vec<Pattern>> = LazyLock::new(|| {
    let names = FILES.names.credential.iter().chain(&FILES.names.secret);
    names.map(|name| Pattern::folded(name)).collect()
});
static CREDENTIAL: LazyLock<Vec<Pattern>> = LazyLock::new(|| {
    let names = FILES.names.credential.iter().cloned();
    let names = names.chain(FILES.names.credential_data.patterns());
    let names = names.chain(FILES.names.version_control.iter().cloned());
    names.map(|name| Pattern::folded(&name)).collect()
});
/// With how many names each has.
static SECRET_PATHS: LazyLock<Vec<(usize, Pattern)>> = LazyLock::new(|| {
    let paths = FILES.names.secret_paths.iter();
    paths
        .map(|path| (path.split('/').count(), Pattern::new(path)))
        .collect()
});

/// All paths are absolute and followed through their links, but `workspace_given`.
///
/// A field that is missing or misspelled is an error: a boundary without its `deny` would open more.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Boundary {
    pub home: PathBuf,
    pub read_roots: Vec<PathBuf>,
    pub write_roots: Vec<PathBuf>,
    /// The user's own patterns for any name of a path.
    pub deny: Vec<String>,
    /// The user's own patterns for whole paths, absolute.
    pub deny_paths: Vec<String>,
    /// Folders never touched.
    pub protected: Vec<PathBuf>,
    /// Hidden files under home that are open, as patterns from there.
    pub hidden_allow: Vec<String>,
    /// Jarvis's own folder, where hidden names are open.
    #[serde(deserialize_with = "given")]
    pub workspace: Option<PathBuf>,
    /// The same as the user wrote it, its links not followed.
    #[serde(deserialize_with = "given")]
    pub workspace_given: Option<PathBuf>,
    /// In a web chat's sandbox every name opens but those of `deny`: all files are its user's own.
    /// What is served to others leaves credentials out all the same.
    pub opens_every_name: bool,
}

/// Nothing only where that is said: left out, it would be an error like the others.
fn given<'a, D: Deserializer<'a>>(from: D) -> Result<Option<PathBuf>, D::Error> {
    Option::deserialize(from)
}

/// Whether a path is one of the folders, or in one.
pub fn inside(path: &Path, folders: &[PathBuf]) -> bool {
    folders.iter().any(|folder| path.starts_with(folder))
}

fn any_named(path: &Path, patterns: &[Pattern]) -> bool {
    path.iter().any(|name| {
        let name = folded(&one_form(&text(name)));
        patterns.iter().any(|pattern| pattern.matches(&name))
    })
}

/// The first `names` of a path, or nothing when it has fewer.
fn start(path: &Path, names: usize) -> Option<String> {
    let start: PathBuf = path.iter().take(names).collect();
    (path.iter().count() >= names).then(|| text(start.as_os_str()))
}

impl Opened {
    /// The same for the second profile, which opens none of the user's files whatever its settings
    /// say (ADR 0043). What they shut stays shut.
    pub fn in_sandbox(self) -> Self {
        Self {
            deny: self.deny,
            ..FILES.sandbox.clone()
        }
    }

    /// Jarvis's own folder, no link in it followed.
    pub fn workspace(&self, home: &Path) -> PathBuf {
        below(home, &self.workspace)
    }
}

/// A path that may begin with `~`. It ends in no `/`, or a link at its end would be taken for what it
/// leads to.
fn below(home: &Path, path: &str) -> PathBuf {
    let path = match path.strip_prefix('~') {
        Some(rest) => home.join(rest.trim_start_matches('/')),
        None => path.into(),
    };
    path.components().collect()
}

/// An entry of `deny` in the one form of a name, a path under home or an absolute one: `~/notes`,
/// `./notes` and `notes/` are all the path `notes` under home.
fn entry(written: &str) -> String {
    let entry = written.trim_matches(is_space);
    match &parts(entry.strip_prefix("~/").unwrap_or(entry))[..] {
        [root, names @ ..] if root.starts_with('/') => format!("{root}{}", names.join("/")),
        names => names.join("/"),
    }
}

/// An entry with a folder in it as a pattern for whole paths. The folders before the first wildcard are
/// followed through their links, as the paths are that it is measured against, and taken literally.
fn anchored(entry: &str, home: &Path) -> String {
    const WILD: [char; 3] = ['*', '?', '['];
    let parts = parts(entry);
    let (base, names) = match &parts[..] {
        [root, names @ ..] if root.starts_with('/') => (Path::new(root), names),
        names => (home, names),
    };
    let wild = names.iter().position(|name| name.contains(WILD));
    let (fixed, open) = names.split_at(wild.unwrap_or(names.len()));
    let head = real(&base.join(fixed.join("/")));
    let mut pattern = String::new();
    for letter in text(head.as_os_str()).chars() {
        match WILD.contains(&letter) {
            true => pattern.extend(['[', letter, ']']),
            false => pattern.push(letter),
        }
    }
    for name in open {
        if !pattern.ends_with('/') {
            pattern.push('/');
        }
        pattern += name;
    }
    pattern
}

/// Whether a path is a file of keys or logins, or what version control keeps.
pub fn is_credential(path: &Path) -> bool {
    any_named(path, &CREDENTIAL)
}

impl Boundary {
    /// What `opened` opens. The folders `shut` are never touched, and `has_workspace` says whether
    /// Jarvis's own folder can be used: it is open to read and to write then.
    pub fn of(opened: &Opened, home: &Path, shut: &[PathBuf], has_workspace: bool) -> Self {
        let home = real(home);
        let given = has_workspace.then(|| opened.workspace(&home));
        let workspace = given.as_deref().map(real);
        let roots = |written: &[String]| {
            let mut roots: Vec<PathBuf> = Vec::new();
            let written = written.iter().map(|root| real(&below(&home, root)));
            for root in written.chain(workspace.clone()) {
                if !roots.contains(&root) {
                    roots.push(root);
                }
            }
            roots
        };
        let entries = opened.deny.iter().map(|written| entry(written));
        let (paths, names): (Vec<_>, _) = entries.partition(|entry| entry.contains('/'));
        Self {
            read_roots: roots(&opened.read_roots),
            write_roots: roots(&opened.write_roots),
            deny: names,
            deny_paths: paths.iter().map(|entry| anchored(entry, &home)).collect(),
            protected: shut.iter().map(|folder| real(folder)).collect(),
            hidden_allow: opened.hidden_allow.clone(),
            workspace,
            workspace_given: given,
            opens_every_name: false,
            home,
        }
    }

    /// Whether the file tools see Jarvis's own folder and nothing else.
    pub fn is_only_workspace(&self) -> bool {
        let is_it = |roots: &[PathBuf]| roots.iter().eq(&self.workspace);
        self.workspace.is_some() && is_it(&self.read_roots) && is_it(&self.write_roots)
    }

    /// Whether a path is inside the workspace. The folder itself is not.
    pub fn in_workspace(&self, path: &Path) -> bool {
        let workspace = self.workspace.as_deref();
        workspace.is_some_and(|workspace| path != workspace && path.starts_with(workspace))
    }

    /// A path as the user says it: under home as `~/…`.
    pub fn show(&self, path: &Path) -> String {
        match path.strip_prefix(&self.home) {
            Ok(below) if below.as_os_str().is_empty() => "~".to_owned(),
            Ok(below) => format!("~/{}", text(below.as_os_str())),
            Err(_) => text(path.as_os_str()),
        }
    }

    /// What a path the model gave leads to. One without a folder is in the workspace: to read, only
    /// if something of that name is there, else it is under home.
    fn resolve(
        &self,
        asked: &str,
        write: bool,
        real: fn(&Path) -> PathBuf,
    ) -> Result<PathBuf, Failed> {
        let asked = asked.trim_matches(is_space);
        if asked.is_empty() || asked.contains('\0') {
            return Err(Failed::new(refused("no_path", "")));
        }
        if asked == "~" || asked.starts_with("~/") {
            let mut path = self.home.clone().into_os_string();
            path.push(&asked[1..]);
            return Ok(real(path.as_ref()));
        }
        if asked.starts_with('~') {
            return Err(Failed::refused(refused("other_home", asked)));
        }
        if asked.starts_with('/') {
            return Ok(real(asked.as_ref()));
        }
        // Its parts put together again have no `/` or `.` at the end, which would follow a link.
        let within = |folder: &PathBuf| folder.join(asked).components().collect::<PathBuf>();
        let inside = self.workspace.as_ref().map(within);
        let found = inside.filter(|path| write || fs::symlink_metadata(path).is_ok());
        Ok(real(&found.unwrap_or_else(|| self.home.join(asked))))
    }

    /// The path below the folder it is judged from: home, else the deepest open one that holds it.
    fn below<'a>(&self, path: &'a Path) -> &'a Path {
        if let Ok(below) = path.strip_prefix(&self.home) {
            return below;
        }
        let roots = self.read_roots.iter().chain(&self.write_roots);
        let below = roots.filter_map(|root| path.strip_prefix(root).ok());
        below
            .min_by_key(|below| below.iter().count())
            .unwrap_or(path)
    }

    /// Whether a path is, or is inside, something never read or written.
    pub fn is_secret(&self, path: &Path) -> bool {
        if inside(path, &self.protected) {
            return true;
        }
        let below = self.below(path);
        let own = self
            .deny
            .iter()
            .map(|name| Pattern::folded(&one_form(name)));
        let own: Vec<_> = own.collect();
        if any_named(below, &own) || (!self.opens_every_name && any_named(below, &SECRET)) {
            return true;
        }
        let denied = |pattern: &String| {
            start(path, Path::new(pattern).iter().count())
                .is_some_and(|start| Pattern::new(&one_form(pattern)).matches(&one_form(&start)))
        };
        self.deny_paths.iter().any(denied)
            || (path.starts_with(&self.home)
                && SECRET_PATHS.iter().any(|(names, pattern)| {
                    start(below, *names).is_some_and(|start| pattern.matches(&start))
                }))
    }

    /// Whether a page that others may see must leave a path out.
    pub fn is_unserved(&self, path: &Path) -> bool {
        self.is_secret(path) || is_credential(self.below(path))
    }

    /// Whether a path is hidden under home and not opened. A `folder` on the way to an open one may be
    /// listed; what is in it is judged one by one.
    pub fn is_hidden(&self, path: &Path, folder: bool) -> bool {
        let Ok(below) = path.strip_prefix(&self.home) else {
            return false;
        };
        let first = below.iter().next().map(text).unwrap_or_default();
        if !first.starts_with('.') {
            return false;
        }
        let depth = below.iter().count();
        !self.hidden_allow.iter().any(|allowed| {
            let allowed = allowed.trim_matches(is_space).trim_end_matches('/');
            let names: Vec<_> = Path::new(allowed).iter().map(text).collect();
            if depth >= names.len() {
                start(below, names.len()).is_some_and(|start| Pattern::new(allowed).matches(&start))
            } else {
                folder && Pattern::new(&names[..depth].join("/")).matches(&text(below.as_os_str()))
            }
        })
    }

    /// The file that a sandbox knows as `/tmp/tool-results/<session>/<file>`. No link may stand on the
    /// way to it.
    fn result(&self, asked: &str) -> Option<PathBuf> {
        let below = asked.trim_matches(is_space).strip_prefix(RESULTS)?;
        let names: Vec<_> = below.split('/').filter(|name| !name.is_empty()).collect();
        let plain = |name: &&str| {
            !name.starts_with('.')
                && name.chars().all(|c| {
                    let group = c.general_category_group();
                    matches!(
                        group,
                        GeneralCategoryGroup::Letter | GeneralCategoryGroup::Number
                    ) || matches!(c, '.' | '_' | '-')
                })
        };
        if !matches!(names.len(), 1 | 2) || !names.iter().all(plain) {
            return None;
        }
        let mut path = real(self.workspace.as_deref()?);
        for name in [SCRATCH, "tool-results"].into_iter().chain(names) {
            path.push(name);
            if path.is_symlink() {
                return None;
            }
        }
        (real(&path) == path && inside(&path, &self.read_roots)).then_some(path)
    }

    /// The path to read, or to list as a `folder`.
    pub fn readable(&self, asked: &str, folder: bool) -> Result<PathBuf, Failed> {
        let result = if folder { None } else { self.result(asked) };
        let known = result.is_some();
        let path = result.map_or_else(|| self.resolve(asked, false, real), Ok)?;
        let shown = self.show(&path);
        if !known && !inside(&path, &self.read_roots) {
            return Err(Failed::refused(refused("read_outside", &shown)));
        }
        if self.is_secret(&path) {
            return Err(Failed::refused(refused("read_private", &shown)));
        }
        if !known && self.is_hidden(&path, folder) {
            let failed = Failed::refused(refused("read_hidden", &shown));
            return Err(failed.note(refused("read_hidden_note", "")));
        }
        Ok(path)
    }

    /// The path to write.
    pub fn writable(&self, asked: &str) -> Result<PathBuf, Failed> {
        self.judged(self.resolve(asked, true, real)?)
    }

    /// The same by the names in the path alone, for a sandbox's folders, which are elsewhere here:
    /// no link of this computer is followed, or told of. Whoever opens the path refuses links.
    pub fn writable_by_name(&self, asked: &str) -> Result<PathBuf, Failed> {
        self.judged(self.resolve(asked, true, plain)?)
    }

    fn judged(&self, path: PathBuf) -> Result<PathBuf, Failed> {
        let shown = self.show(&path);
        let no = |why| Err(Failed::refused(refused(why, &shown)));
        if self.workspace.as_ref() == Some(&path) {
            return Err(Failed::new(refused("write_workspace", &shown)));
        }
        let workspace = self.workspace.as_deref();
        if workspace.is_some_and(|workspace| path.starts_with(workspace.join(SCRATCH))) {
            return no("write_scratch");
        }
        let roots = self.write_roots.iter().filter(|root| path != **root);
        let below = roots.filter_map(|root| Some((root, path.strip_prefix(root).ok()?)));
        let Some((root, below)) = below.min_by_key(|(_, below)| below.iter().count()) else {
            return no("write_outside");
        };
        if workspace == Some(root) {
            let kept = &FILES.names.version_control;
            let kept: Vec<_> = kept.iter().map(|name| Pattern::folded(name)).collect();
            if !self.opens_every_name && any_named(below, &kept) {
                return no("write_version_control");
            }
        } else if below.iter().any(|name| text(name).starts_with('.')) {
            return no("write_hidden");
        }
        if self.is_secret(&path) {
            return no("write_private");
        }
        Ok(path)
    }
}
