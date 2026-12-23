//! The checkout that an update moves forward, and where Git gets its new commits.

use std::path::{Path, PathBuf};

use toml_edit::DocumentMut;

use crate::{
    contract::of_updates,
    place::Place,
    steps::{Steps, Trouble, failed},
};

/// The checked-out branch of the releases, and the remote it follows.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Checkout {
    pub root: PathBuf,
    pub branch: String,
    pub remote: String,
}

/// The checkout whose `.venv` this Jarvis runs from.
///
/// # Errors
///
/// It does not run from one.
pub fn root(place: &Place) -> Result<PathBuf, Trouble> {
    let environment = Path::new(&place.python).parent().and_then(Path::parent);
    let environment = environment.filter(|folder| folder.ends_with(".venv"));
    let root = environment.and_then(Path::parent);
    let root = root.filter(|root| root.join(".git").exists());
    let root = root.ok_or_else(|| failed("no_checkout", &[]))?;
    Ok(root.canonicalize()?)
}

/// Whether Git takes a word for the name of a remote, and never for an option or an address.
fn names_a_remote(word: &str) -> bool {
    let letter = |byte: u8| byte.is_ascii_alphanumeric() || byte == b'_';
    word.bytes().next().is_some_and(letter)
        && word
            .bytes()
            .all(|byte| letter(byte) || b"./-".contains(&byte))
}

impl Checkout {
    /// Finds the checkout, which has to be on `branch` and follow the same branch of a remote.
    ///
    /// # Errors
    ///
    /// It is not, or does not.
    pub fn installed(steps: &mut Steps<'_>, branch: &str) -> Result<Self, Trouble> {
        let root = root(steps.place)?;
        let whole = format!("refs/heads/{branch}");
        if steps.git(&root, &["check-ref-format", &whole])?.code != 0 {
            return Err(failed("no_branch_name", &[]));
        }
        let current = steps.git(&root, &["symbolic-ref", "--quiet", "HEAD"])?;
        if current.code != 0 || current.out.trim() != whole {
            return Err(failed("other_branch", &[("branch", branch)]));
        }
        let mut follows = |what: &str| -> Result<String, Trouble> {
            let key = format!("branch.{branch}.{what}");
            let said = steps.git(&root, &["config", "--get", &key])?.out;
            Ok(said.trim().to_owned())
        };
        let (remote, upstream) = (follows("remote")?, follows("merge")?);
        if upstream != whole
            || !names_a_remote(&remote)
            || steps.git(&root, &["remote", "get-url", &remote])?.code != 0
        {
            return Err(failed("no_upstream", &[("branch", branch)]));
        }
        Ok(Self {
            root,
            branch: branch.to_owned(),
            remote,
        })
    }

    /// Where Git keeps the last commit it fetched of the branch.
    pub fn remote_ref(&self) -> String {
        format!("refs/remotes/{}/{}", self.remote, self.branch)
    }

    /// The commit the checkout is at.
    ///
    /// # Errors
    ///
    /// Something in it was edited, or is not in Git.
    pub fn clean_head(&self, steps: &mut Steps<'_>) -> Result<String, Trouble> {
        let status = ["status", "--porcelain", "--untracked-files=all"];
        if !steps.read_git(&self.root, &status)?.is_empty() {
            return Err(failed("edited", &[]));
        }
        self.head(steps)
    }

    pub fn head(&self, steps: &mut Steps<'_>) -> Result<String, Trouble> {
        steps.read_git(&self.root, &["rev-parse", "--verify", "HEAD"])
    }

    /// Fetches the one branch, without tags or submodules, and returns its last commit.
    ///
    /// # Errors
    ///
    /// It could not be fetched.
    pub fn fetch(&self, steps: &mut Steps<'_>) -> Result<String, Trouble> {
        let what = format!("+refs/heads/{}:{}", self.branch, self.remote_ref());
        let fetched = steps.git(
            &self.root,
            &[
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                "--no-auto-maintenance",
                "--no-write-fetch-head",
                "--refmap=",
                &self.remote,
                &what,
            ],
        )?;
        if fetched.code != 0 {
            let about = [("remote", &*self.remote), ("branch", &self.branch)];
            return Err(failed("not_fetched", &about));
        }
        let commit = format!("{}^{{commit}}", self.remote_ref());
        steps.read_git(&self.root, &["rev-parse", "--verify", &commit])
    }

    /// Makes sure that the way from one commit to the other only goes forward.
    ///
    /// # Errors
    ///
    /// The checkout has commits that the remote branch lacks.
    pub fn forward(
        &self,
        steps: &mut Steps<'_>,
        before: &str,
        target: &str,
    ) -> Result<(), Trouble> {
        let forward = ["merge-base", "--is-ancestor", before, target];
        match steps.git(&self.root, &forward)?.code {
            0 => Ok(()),
            _ => Err(failed("not_forward", &[])),
        }
    }

    /// Says what an update from one commit to the other brings.
    pub fn describe(
        &self,
        steps: &mut Steps<'_>,
        before: &str,
        target: &str,
    ) -> Result<(), Trouble> {
        let about = [
            ("remote", &*self.remote),
            ("branch", &self.branch),
            ("before", start_of(before)),
            ("target", start_of(target)),
        ];
        steps.talk.say(&of_updates("offered", &about));
        let old = self.version_at(steps, before)?;
        let new = self.version_at(steps, target)?;
        if let (Some(old), Some(new)) = (old, new) {
            let name = if old == new { "same" } else { "newer" };
            let about = [("old", &*old), ("new", &new)];
            steps
                .talk
                .say(&of_updates(&format!("{name}_version"), &about));
        }
        let commits = format!("{before}..{target}");
        for asked in [
            &["log", "--oneline", &commits][..],
            &["diff", "--stat", before, target],
        ] {
            let said = steps.read_git(&self.root, asked)?;
            steps.talk.line(&said);
        }
        Ok(())
    }

    /// The version that `pyproject.toml` has at a commit, if it has one.
    fn version_at(&self, steps: &mut Steps<'_>, commit: &str) -> Result<Option<String>, Trouble> {
        let file = steps.git(&self.root, &["show", &format!("{commit}:pyproject.toml")])?;
        if file.code != 0 {
            return Ok(None);
        }
        let project = file.out.parse::<DocumentMut>().ok();
        let version = project.as_ref().and_then(|all| {
            let version = all.get("project")?.get("version")?;
            version.as_str()
        });
        Ok(version.map(str::to_owned))
    }
}

/// A commit as it is shown.
pub fn start_of(commit: &str) -> &str {
    commit.get(..12).unwrap_or(commit)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_remote_is_a_name_and_never_an_option_or_an_address() {
        for name in ["origin", "a-b/c.d", "_1"] {
            assert!(names_a_remote(name), "{name}");
        }
        for word in [
            "",
            "-origin",
            "--upload-pack=x",
            "https://git.example/c",
            "a b",
            "ä",
            ".",
        ] {
            assert!(!names_a_remote(word), "{word}");
        }
    }
}
