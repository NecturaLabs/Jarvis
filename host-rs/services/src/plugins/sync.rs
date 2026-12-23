//! Downloads what the enabled plugins need, and brings it up to date once a commit has waited.

use std::path::{Path, PathBuf};

use jarvis_settings::address::cloned;
use jarvis_tools_guides::market::{self, MARKETPLACES, SOURCES, Source, folder_of};
use serde_json::{Map, Value};

use super::{
    Downloads, Settings, Trouble, With,
    change::{Action, Change},
    fetch::{self, Fresh, Wants},
    fields, is_there, say, short,
};
use crate::steps::{self, Steps};

/// A repository that the settings call for.
#[derive(Clone, Debug)]
pub struct Wanted {
    /// What `jarvisctl plugins` calls it: a marketplace as the settings name it, or
    /// `plugin@marketplace`.
    pub name: String,
    pub folder: PathBuf,
    pub address: String,
    /// Whether it is a marketplace, and not a plugin in a repository of its own.
    pub market: bool,
    /// The marketplace that it is or comes from, as the settings name it.
    pub spec: String,
}

/// The marketplaces of the settings.
pub fn markets(settings: &Settings, root: &Path) -> Vec<Wanted> {
    let of = |spec: &String| {
        Some(Wanted {
            name: spec.clone(),
            folder: root.join(MARKETPLACES).join(folder_of(spec).ok()?),
            address: cloned(spec).ok()?,
            market: true,
            spec: spec.clone(),
        })
    };
    settings.marketplaces.iter().filter_map(of).collect()
}

/// The enabled plugins that have a repository of their own, by the marketplaces as they are now.
pub fn apart(settings: &Settings, enabled: &[String], root: &Path) -> Vec<Wanted> {
    let mut all: Vec<Wanted> = Vec::new();
    for spec in &settings.marketplaces {
        let Ok(market) = market::read(root, spec) else {
            continue;
        };
        for name in enabled {
            let Some((plugin, marketplace)) = name.split_once('@') else {
                continue;
            };
            let entry = market.entries.iter().find(|entry| entry.name == plugin);
            let entry = entry.filter(|_| marketplace == market.name);
            if let Some(Source::Repository { folder, address }) = entry.map(|entry| &entry.source)
                && all.iter().all(|other| other.address != *address)
            {
                all.push(Wanted {
                    name: name.clone(),
                    folder: root.join(SOURCES).join(folder),
                    address: address.clone(),
                    market: false,
                    spec: spec.clone(),
                });
            }
        }
    }
    all
}

/// A commit that may be used, or that none may yet.
enum Ready {
    Fresh(Fresh),
    Held(Change),
}

impl Downloads<'_> {
    /// Downloads what is missing and, with `update`, brings the rest up to date. One repository that
    /// fails does not keep the others from it.
    ///
    /// An update moves on to a commit only once it has waited since Jarvis first saw it, or was
    /// accepted. So does the first download of a plugin whose marketplace was there before: that
    /// goes by the folders alone, so that no record has to outlast a crash.
    ///
    /// # Errors
    ///
    /// The user stopped it, or the commits that were seen could not be written down.
    pub fn sync(&mut self, update: bool) -> Result<Vec<Change>, Trouble> {
        if self.settings.enabled.is_empty() {
            return Ok(Vec::new());
        }
        let mut new = Vec::new();
        let mut changes = Vec::new();
        let markets = markets(&self.settings, &self.root);
        for wanted in &markets {
            let change = self.brought(wanted, update, false)?;
            if change.action == Action::Downloaded {
                new.push(&*wanted.spec);
            }
            changes.push(change);
        }
        let apart = apart(&self.settings, &self.settings.enabled, &self.root);
        for wanted in &apart {
            changes.push(self.brought(wanted, update, !new.contains(&&*wanted.spec))?);
        }
        let wanted = markets.iter().chain(&apart);
        let wanted: Vec<_> = wanted.map(|wanted| &*wanted.address).collect();
        self.heads.keep_only(&wanted);
        self.save_heads()?;
        Ok(changes)
    }

    /// [`Self::bring`], written to the audit log.
    fn brought(&mut self, wanted: &Wanted, update: bool, holds: bool) -> Result<Change, Trouble> {
        let change = self.bring(wanted, update, holds);
        // At once, for the next one may be stopped. That it failed counts at the end.
        let _ = self.save_heads();
        let change = change?;
        if !change.repeat {
            self.record(change.event());
        }
        Ok(change)
    }

    /// Downloads a repository that is missing, else brings it up to date with `update`. With `holds`
    /// a first download waits, too.
    ///
    /// # Errors
    ///
    /// The user stopped it. Everything else is a change that failed.
    pub(super) fn bring(
        &mut self,
        wanted: &Wanted,
        update: bool,
        holds: bool,
    ) -> Result<Change, Trouble> {
        let name = &wanted.name;
        let made = match (is_there(&wanted.folder), update, holds) {
            (true, true, _) => self.refresh(wanted),
            (true, false, _) => {
                let head = self.git.head(&wanted.folder);
                head.map(|(commit, _)| Change::of(name, Action::Current, "", &commit))
            }
            (false, _, true) => self.first(wanted),
            (false, _, false) => self.download(wanted),
        };
        match made {
            Err(Trouble::Stopped) => Err(Trouble::Stopped),
            Err(why) => Ok(Change::failed(name, short(&why.to_string()))),
            Ok(change) => Ok(change),
        }
    }

    fn wants<'w>(&self, wanted: &'w Wanted) -> Wants<'w> {
        Wants {
            address: &wanted.address,
            within: wanted.folder.parent().unwrap_or(&wanted.folder),
            market: wanted.market,
            most_bytes: self.most_bytes,
        }
    }

    /// Downloads the newest commit, which need not wait.
    fn download(&mut self, wanted: &Wanted) -> Result<Change, Trouble> {
        let wants = self.wants(wanted);
        let fetched = fetch::fetch(&mut self.git, &wants, &[])?;
        let mut change = Change::of(&wanted.name, Action::Downloaded, "", "");
        if let Some(fresh) = &fetched.fresh {
            fetch::place(&wanted.folder, fresh)?;
            change.after.clone_from(&fresh.commit);
        }
        Ok(change)
    }

    /// Downloads a repository for the first time, once a commit of it may be used.
    fn first(&mut self, wanted: &Wanted) -> Result<Change, Trouble> {
        let wants = self.wants(wanted);
        fetch::prepare(wants.within)?;
        let newest = self.git.newest(wants.within, wants.address)?;
        let fresh = match self.ready(wanted, "", &newest)? {
            Ready::Held(change) => return Ok(change),
            Ready::Fresh(fresh) => fresh,
        };
        fetch::place(&wanted.folder, &fresh)?;
        self.heads.moved(&wanted.address, &fresh.commit);
        let (name, commit) = (&wanted.name, &fresh.commit);
        Ok(Change::of(name, Action::Downloaded, "", commit))
    }

    /// Moves a repository on to the newest commit that may be used.
    fn refresh(&mut self, wanted: &Wanted) -> Result<Change, Trouble> {
        let Wanted {
            name,
            folder,
            address,
            ..
        } = wanted;
        let (before, _) = self.git.head(folder)?;
        let newest = self.git.newest(self.wants(wanted).within, address)?;
        if newest == before {
            self.heads.clear(address);
            return Ok(Change::of(name, Action::Current, &before, &before));
        }
        let mut fresh = match self.ready(wanted, &before, &newest)? {
            Ready::Held(change) => return Ok(change),
            Ready::Fresh(fresh) => fresh,
        };
        fetch::builds_on(&mut self.git, &mut fresh, folder, &before, self.most_bytes)?;
        let delta = fetch::delta(&mut self.git, &fresh, folder, &before, self.most_bytes)?;
        fetch::swap(folder, &fresh)?;
        self.heads.moved(address, &fresh.commit);
        Ok(Change {
            delta,
            ..Change::of(name, Action::Updated, &before, &fresh.commit)
        })
    }

    /// The newest commit that may be used, brought beside. `newest` is seen now, if it was not
    /// before; the one that may be used can be older. Those that are no longer on the branch are
    /// forgotten.
    fn ready(&mut self, wanted: &Wanted, before: &str, newest: &str) -> Result<Ready, Trouble> {
        let Wanted { name, address, .. } = wanted;
        let (now, wait) = ((self.clock)(), self.wait());
        self.heads.see(address, newest, now);
        let ready = self.heads.ready(address, before, now, wait);
        if !ready.is_empty() {
            let wants = self.wants(wanted);
            let fetched = fetch::fetch(&mut self.git, &wants, &ready)?;
            for (commit, why) in &fetched.off {
                self.heads.forget(address, commit);
                self.record(fields(&[
                    ("name", name),
                    ("result", "dropped"),
                    ("before", before),
                    ("after", commit),
                    ("error", why),
                ]));
            }
            if let Some(fresh) = fetched.fresh {
                return Ok(Ready::Fresh(fresh));
            }
        }
        let until = self.heads.next(address, before, now, wait);
        let repeat = !self.heads.announce(address, newest, until);
        Ok(Ready::Held(Change {
            until,
            repeat,
            ..Change::of(name, Action::Held, before, newest)
        }))
    }
}

/// Brings the plugins up to date as a part of `jarvisctl update --apply`, if the user wants that. What
/// goes wrong is said and ends no update.
///
/// # Errors
///
/// The user stopped it.
pub fn of_update(steps: &mut Steps<'_>, values: &Map<String, Value>) -> Result<(), steps::Trouble> {
    let is_wanted = Settings::of(values).is_ok_and(|settings| settings.auto_update);
    if !is_wanted || !Downloads::is_used(values) {
        return Ok(());
    }
    let with = With::now(steps.place, values, &mut *steps.ways, steps.audit);
    match Downloads::begin(with).and_then(|mut downloads| downloads.sync(true)) {
        Err(Trouble::Stopped) => return Err(steps::Trouble::Stopped),
        Err(why) => {
            let why = why.to_string();
            steps.talk.warn(&say("not_updated", &[("why", &why)]));
            let about = [
                ("name", "all"),
                ("result", "failed"),
                ("error", &*short(&why)),
            ];
            (steps.audit)("plugin", fields(&about));
        }
        Ok(changes) => {
            for change in changes {
                let line = say("of_update", &[("line", &change.line())]);
                match change.action {
                    Action::Failed => steps.talk.warn(&line),
                    Action::Current | Action::Held => {} // the doctor tells of one that is held
                    _ => steps.talk.say(&line),
                }
            }
        }
    }
    Ok(())
}
