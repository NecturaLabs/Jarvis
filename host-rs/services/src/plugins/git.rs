//! Runs Git with the settings and the variables that the contract has for it, and no others.

use std::{env, io, path::Path, time::Duration};

use jarvis_settings::words::strip;
use rustix::io::Errno;

use super::{KNOWS, Trouble, because, short, shown};
use crate::{
    contract::filled,
    python::trouble,
    runner::MOST,
    ways::{Call, Ways},
};

/// What Git and the system say when there is no more memory.
const NO_MEMORY: [&str; 2] = ["out of memory", "cannot allocate memory"];

pub struct Git<'a> {
    pub ways: &'a mut dyn Ways,
}

/// How one call of Git is run.
#[derive(Clone, Copy, Default)]
pub struct How<'a> {
    /// Whether it talks to a server, which takes longer.
    pub far: bool,
    /// Whether what it makes is too large by now. It is stopped then.
    pub too_big: Option<&'a dyn Fn() -> bool>,
    /// Whether it must answer from what is there, and fetch nothing.
    pub local: bool,
    /// The tree that the attributes of the files come from, in place of the repository's own.
    pub attributes: Option<&'a str>,
}

/// What Git printed.
pub struct Said {
    pub code: i32,
    /// Its answer, else what it said went wrong.
    pub text: String,
    /// Whether that is all. A server or a repository can have Git say more than is read.
    pub is_whole: bool,
}

impl Git<'_> {
    pub fn run(&mut self, within: &Path, args: &[&str], how: How<'_>) -> Result<Said, Trouble> {
        let gets = &KNOWS.git;
        let mut all = vec!["git".to_owned()];
        for setting in &gets.settings {
            all.extend(["-c".to_owned(), setting.clone()]);
        }
        all.extend(args.iter().map(|arg| (*arg).to_owned()));
        let inherited = gets.inherited.iter().filter(|name| *name != "PATH");
        let inherited: Vec<_> = inherited
            .filter_map(|name| Some((name.as_str(), env::var(name).ok()?)))
            .collect();
        let mut with: Vec<(&str, &str)> = Vec::new();
        with.extend(inherited.iter().map(|(name, value)| (*name, &**value)));
        with.extend(
            gets.environment
                .iter()
                .map(|(name, value)| (&**name, &**value)),
        );
        if how.local {
            with.extend(gets.local.iter().map(|(name, value)| (&**name, &**value)));
        }
        with.extend(how.attributes.map(|tree| (&*gets.attributes_of, tree)));
        // The plugins' folder can lie in a repository of the user's, which has settings, too.
        let above = within.parent().unwrap_or(within).to_string_lossy();
        with.push((&gets.not_above, &above));
        let seconds = match how.far {
            true => KNOWS.limits.clone_s,
            false => KNOWS.limits.git_s,
        };
        let bytes = KNOWS.limits.git_bytes.to_string();
        let started_by = gets.started_by.iter();
        let started_by: Vec<_> = started_by
            .map(|word| filled(word, &[("bytes", &bytes)]))
            .collect();
        let call = Call {
            started_by: &started_by,
            with: &with,
            alone: true,
            too_much: how.too_big,
            only_start: true,
            ..Call::of(&all, within, Duration::from_secs(seconds))
        };
        let ended = self.ways.run(&call).map_err(|why| {
            if self.ways.stopped() {
                return Trouble::Stopped;
            }
            let missing = trouble(&io::Error::from(Errno::NOENT), "git");
            match why == missing {
                true => because("no_git", &[]),
                false => Trouble::Because(short(&why)),
            }
        })?;
        // A `\r` alone ends no line. A guide could make one look like another in a review.
        let answer = strip(&ended.out.replace("\r\n", "\n")).to_owned();
        Ok(Said {
            code: ended.code,
            is_whole: ended.out.len() < MOST,
            text: match answer.is_empty() {
                true => strip(&ended.err.replace('\r', "\n")).to_owned(),
                false => answer,
            },
        })
    }

    /// What Git answers. Failing, or saying more than is read, is an error.
    pub fn read(&mut self, within: &Path, args: &[&str], how: How<'_>) -> Result<String, Trouble> {
        let said = self.read_start(within, args, how)?;
        match said.is_whole {
            true => Ok(said.text),
            false => Err(because("git_endless", &[("command", args[0])])),
        }
    }

    /// What Git answers, or the start of it.
    pub fn read_start(
        &mut self,
        within: &Path,
        args: &[&str],
        how: How<'_>,
    ) -> Result<Said, Trouble> {
        let said = self.run(within, args, how)?;
        if said.code == 0 || !said.is_whole {
            return Ok(said);
        }
        let text = said.text.to_lowercase();
        if NO_MEMORY.iter().any(|words| text.contains(words)) {
            let limit = (KNOWS.limits.git_bytes >> 20).to_string();
            let about = [("command", args[0]), ("limit", &limit)];
            return Err(because("git_memory", &about));
        }
        let about = [("command", args[0]), ("why", &*short(&shown(&said.text)))];
        Err(because("git_failed", &about))
    }

    /// The commit a repository is at, and its date.
    pub fn head(&mut self, folder: &Path) -> Result<(String, String), Trouble> {
        let args = ["log", "-1", "--format=%H %cI"];
        let said = self.read(folder, &args, How::default())?;
        let (commit, date) = said.split_once(' ').unwrap_or((&said, ""));
        Ok((commit.to_owned(), date.to_owned()))
    }

    /// The commit that the repository at `address` names as its newest.
    pub fn newest(&mut self, within: &Path, address: &str) -> Result<String, Trouble> {
        let args = ["ls-remote", "--", address, "HEAD"];
        let said = self.read_start(within, &args, How::default())?.text;
        let named = said.split_whitespace().next().unwrap_or_default();
        match is_commit(named) {
            true => Ok(named.to_owned()),
            false => Err(because("no_head", &[])),
        }
    }
}

/// Whether a text is the whole name of a commit, which Git can be given as such.
pub fn is_commit(name: &str) -> bool {
    matches!(name.len(), 40 | 64) && is_start(name)
}

/// Whether a text can be the start of a commit's name.
pub fn is_start(name: &str) -> bool {
    name.bytes()
        .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

/// The tree without files of the kind of repository that has this commit.
pub fn empty_tree(commit: &str) -> &'static str {
    let tree = KNOWS.git.empty_tree.get(&commit.len().to_string());
    tree.map(String::as_str).unwrap_or_default()
}
