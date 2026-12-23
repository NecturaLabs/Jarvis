//! What a commit that waits changes, for the user to read before it is used, and to accept.

use serde::Serialize;

use super::{
    Downloads, KNOWS, Trouble, because,
    change::{Delta, when},
    fetch, fields,
    git::is_start,
    is_folder, say, short, shown, start_of,
    sync::{Wanted, apart, markets},
};

/// What was found of one repository.
#[derive(Clone, Debug, Serialize)]
pub struct Reviewed {
    pub name: String,
    /// The commit that is used, or nothing.
    pub installed: String,
    /// `current`, `held` or `failed`.
    pub state: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(flatten)]
    pub waits: Option<Waiting>,
}

/// A commit that waits.
#[derive(Clone, Debug, Serialize)]
pub struct Waiting {
    pub waiting: String,
    pub first_seen: String,
    pub eligible: String,
    pub files: Vec<String>,
    #[serde(rename = "skill_files")]
    pub guides: Vec<String>,
    #[serde(rename = "new_sources")]
    pub sources: Vec<String>,
    /// How the text of the guides changes.
    pub diff: String,
    /// How the marketplace's file changes.
    pub market_diff: String,
    /// Whether that is not all of it.
    pub diff_cut: bool,
    pub accepted: bool,
    /// Why it could not be accepted.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub refused: Option<String>,
}

/// Why a commit cannot be accepted as it was asked, whatever waits.
pub fn is_wrong(only: Option<&str>, accept: &str) -> Option<String> {
    let least = KNOWS.limits.accept;
    if accept.is_empty() {
        None
    } else if only.is_none() {
        Some(say("accept_which", &[]))
    } else if !(least..=64).contains(&accept.len()) || !is_start(accept) {
        Some(say("accept_what", &[("limit", &least.to_string())]))
    } else {
        None
    }
}

impl Downloads<'_> {
    /// Looks at what waits in each repository, or in the one named `only`. With `accept`, the start
    /// of the commit that was read about, the next update takes that at once. It must be the one
    /// that waits, and all it changes must have been shown.
    ///
    /// # Errors
    ///
    /// There is no such repository, the user stopped it, or what was seen or accepted could not be
    /// written down.
    pub fn review(&mut self, only: Option<&str>, accept: &str) -> Result<Vec<Reviewed>, Trouble> {
        let mut all = markets(&self.settings, &self.root);
        all.extend(apart(&self.settings, &self.settings.enabled, &self.root));
        let mut found = Vec::new();
        for wanted in &all {
            // A plugin that is not downloaded yet waits, too.
            let is_asked = only.is_none_or(|only| only == wanted.name)
                && (wanted.folder.is_dir() || !wanted.market);
            if is_asked {
                let reviewed = self.look(wanted, accept)?;
                if let Some(waits) = reviewed.waits.as_ref().filter(|waits| waits.accepted) {
                    self.record(fields(&[
                        ("name", &wanted.name),
                        ("result", "accepted"),
                        ("before", &reviewed.installed),
                        ("after", &waits.waiting),
                    ]));
                }
                found.push(reviewed);
            }
        }
        if let Some(only) = only.filter(|only| all.iter().all(|wanted| wanted.name != *only)) {
            let names: Vec<_> = all.iter().map(|wanted| &*wanted.name).collect();
            let about = [("name", only), ("names", &*names.join(", "))];
            return Err(because("no_repository", &about));
        }
        self.save_heads()?;
        Ok(found)
    }

    fn look(&mut self, wanted: &Wanted, accept: &str) -> Result<Reviewed, Trouble> {
        let installed = match wanted.folder.is_dir() {
            true => self.git.head(&wanted.folder)?.0,
            false => String::new(),
        };
        let mut reviewed = Reviewed {
            name: wanted.name.clone(),
            installed: installed.clone(),
            state: "current",
            error: None,
            waits: None,
        };
        match self.waiting(wanted, &installed, accept) {
            Err(Trouble::Stopped) => return Err(Trouble::Stopped),
            Err(why) => {
                reviewed.state = "failed";
                reviewed.error = Some(short(&why.to_string()));
            }
            Ok(None) => {}
            Ok(waits) => {
                reviewed.state = "held";
                reviewed.waits = waits;
            }
        }
        Ok(reviewed)
    }

    fn waiting(
        &mut self,
        wanted: &Wanted,
        installed: &str,
        accept: &str,
    ) -> Result<Option<Waiting>, Trouble> {
        let Wanted {
            folder, address, ..
        } = wanted;
        let now = (self.clock)();
        let within = folder.parent().filter(|within| is_folder(within));
        if within.is_none() {
            fetch::prepare(folder.parent().unwrap_or(folder))?;
        }
        let newest = self
            .git
            .newest(folder.parent().unwrap_or(folder), address)?;
        if newest == installed {
            self.heads.clear(address);
            return Ok(None);
        }
        self.heads.see(address, &newest, now);
        let (delta, [diff, market_diff], is_whole) = self.compared(wanted, installed, &newest)?;
        let most = KNOWS.limits.review;
        let first = self.heads.first_seen(address, &newest).unwrap_or(now);
        let shown_all = |all: &[String]| all.iter().map(|one| shown(one)).collect();
        let start = |text: &str| text.chars().take(most).collect::<String>();
        let is_cut = |text: &str| text.chars().nth(most).is_some();
        let mut waiting = Waiting {
            first_seen: when(first),
            eligible: when(first + self.wait()),
            files: shown_all(&delta.files),
            guides: shown_all(&delta.guides),
            sources: shown_all(&delta.sources),
            diff_cut: !is_whole || is_cut(&diff) || is_cut(&market_diff),
            diff: start(&diff),
            market_diff: start(&market_diff),
            accepted: false,
            refused: None,
            waiting: newest,
        };
        if !accept.is_empty() {
            waiting.refused = refused(&waiting, accept);
            waiting.accepted = waiting.refused.is_none();
        }
        if waiting.accepted {
            self.heads.accept(address, &waiting.waiting, now);
        }
        Ok(Some(waiting))
    }

    /// What a commit changes: which files, the text of the guides and of the marketplace's file, and
    /// whether those are whole. It is brought beside what is used and removed again.
    fn compared(
        &mut self,
        wanted: &Wanted,
        installed: &str,
        newest: &str,
    ) -> Result<(Delta, [String; 2], bool), Trouble> {
        let wants = fetch::Wants {
            address: &wanted.address,
            within: wanted.folder.parent().unwrap_or(&wanted.folder),
            market: false, // one that is none is shown as well
            most_bytes: self.most_bytes,
        };
        let fetched = fetch::fetch(&mut self.git, &wants, &[newest.to_owned()])?;
        let Some(mut fresh) = fetched.fresh else {
            let mut off = fetched.off.into_iter();
            let why = off.next().map(|(_, why)| why).unwrap_or_default();
            return Err(Trouble::OffBranch(why));
        };
        let folder = &wanted.folder;
        if !installed.is_empty() {
            fetch::builds_on(
                &mut self.git,
                &mut fresh,
                folder,
                installed,
                self.most_bytes,
            )?;
        }
        let delta = fetch::delta(&mut self.git, &fresh, folder, installed, self.most_bytes)?;
        let base = fetch::base(installed, newest);
        let market = jarvis_tools_guides::market::FILE.join("/");
        let mut is_whole = true;
        let mut diff = |path: &str| {
            let mut args = vec!["diff"];
            args.extend(KNOWS.git.text_diff.iter().map(String::as_str));
            args.extend([base, newest, "--", path]);
            let said = fetch::compared(&mut self.git, &fresh, &args, self.most_bytes)?;
            is_whole &= said.is_whole;
            Ok::<_, Trouble>(shown(&said.text))
        };
        let diffs = [diff(":(glob)**/skills/*/SKILL.md")?, diff(&market)?];
        Ok((delta, diffs, is_whole))
    }
}

/// Why the commit that waits cannot be accepted.
fn refused(waiting: &Waiting, accept: &str) -> Option<String> {
    if waiting.diff_cut {
        return Some(say("accept_cut", &[]));
    }
    let about = [
        ("waiting", start_of(&waiting.waiting)),
        ("accept", start_of(accept)),
    ];
    (!waiting.waiting.starts_with(accept)).then(|| say("accept_other", &about))
}
