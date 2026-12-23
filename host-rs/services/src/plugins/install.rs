//! `jarvisctl plugins install` and `uninstall`.

use super::{
    Downloads, Trouble, because,
    change::{Action, Change},
    fetch, fields, is_there, say,
    sync::{Wanted, apart, markets},
};
use jarvis_tools_guides::{
    market::{self, SOURCES, Source},
    opened::Unread,
    text::is_name,
};

/// A plugin that was found, with all it needs downloaded.
pub struct Installed {
    pub marketplace: String,
    /// The marketplaces that were downloaded to find it, as the settings name them.
    pub fetched: Vec<String>,
    /// Its own repository, when that has to wait.
    pub waits: Option<Change>,
}

/// Whether a word names a plugin as `plugin@marketplace`.
pub fn is_plugin(word: &str) -> bool {
    word.split_once('@')
        .is_some_and(|(plugin, marketplace)| is_name(plugin) && is_name(marketplace))
}

/// Whether the repository of a marketplace is called like the marketplace that is looked for.
fn is_called(spec: &str, marketplace: &str) -> bool {
    let spec = spec.trim_end_matches('/');
    let spec = spec.strip_suffix(".git").unwrap_or(spec);
    spec.rsplit('/').next() == Some(marketplace)
}

impl Downloads<'_> {
    /// Downloads what a plugin needs: its marketplace and, if it has one, its own repository. That
    /// one waits like an update when the marketplace was there before.
    ///
    /// # Errors
    ///
    /// It was not found, or could not be downloaded.
    pub fn install(&mut self, plugin: &str) -> Result<Installed, Trouble> {
        let (name, marketplace) = plugin.split_once('@').unwrap_or((plugin, ""));
        let (wanted, fetched) = self.find(name, marketplace, plugin)?;
        let mut waits = None;
        if let Some(wanted) = wanted {
            let holds = !is_there(&wanted.folder) && !fetched.contains(&wanted.spec);
            let change = self.bring(&wanted, false, holds)?;
            self.save_heads()?;
            if change.action == Action::Failed {
                return Err(Trouble::Because(change.error));
            }
            if change.action == Action::Held {
                if !change.repeat {
                    self.record(change.event());
                }
                waits = Some(change);
            }
        }
        self.record(fields(&[("name", plugin), ("result", "installed")]));
        Ok(Installed {
            marketplace: marketplace.to_owned(),
            fetched,
            waits,
        })
    }

    /// The repository of a plugin, if it has one of its own, and the marketplaces that were
    /// downloaded to find it. Those that are there are asked first, then those whose repository is
    /// called like the marketplace.
    fn find(
        &mut self,
        name: &str,
        marketplace: &str,
        plugin: &str,
    ) -> Result<(Option<Wanted>, Vec<String>), Trouble> {
        let all = markets(&self.settings, &self.root).into_iter();
        let (have, mut missing): (Vec<_>, Vec<_>) =
            all.partition(|market| is_there(&market.folder));
        missing.sort_by_key(|market| !is_called(&market.spec, marketplace));
        let mut failures = String::new();
        let mut fetched = Vec::new();
        let said = |fetched: &[String]| match fetched {
            [] => String::new(),
            _ => say("fetched", &[("marketplaces", &fetched.join(", "))]),
        };
        for wanted in have.iter().chain(&missing) {
            let spec = &wanted.spec;
            if !is_there(&wanted.folder) {
                let change = self.bring(wanted, false, false)?;
                let is_there = change.action == Action::Downloaded;
                let result = ("result", change.action.name());
                self.record(match is_there {
                    true => fields(&[("name", spec), result, ("after", &change.after)]),
                    false => fields(&[("name", spec), result, ("error", &change.error)]),
                });
                if !is_there {
                    failures += &format!("; {spec}: {}", change.error);
                    continue;
                }
                fetched.push(spec.clone());
            }
            let market = match market::read(&self.root, spec) {
                Ok(market) => market,
                Err(why) => {
                    let why = match why {
                        Unread::Missing => say("no_marketplace", &[]),
                        Unread::Because(why) => why,
                    };
                    failures += &format!("; {spec}: {why}");
                    continue;
                }
            };
            if market.name != marketplace {
                continue;
            }
            let Some(entry) = market.entries.iter().find(|entry| entry.name == name) else {
                let listed: Vec<_> = market.entries.iter().map(|entry| &*entry.name).collect();
                let listed = match &*listed {
                    [] => say("none", &[]),
                    _ => listed.join(", "),
                };
                return Err(because(
                    "no_plugin",
                    &[
                        ("marketplace", marketplace),
                        ("name", name),
                        ("listed", &listed),
                        ("fetched", &said(&fetched)),
                    ],
                ));
            };
            let own = match &entry.source {
                Source::Folder(_) => None,
                Source::Repository { folder, address } => Some(Wanted {
                    name: plugin.to_owned(),
                    folder: self.root.join(SOURCES).join(folder),
                    address: address.clone(),
                    market: false,
                    spec: spec.clone(),
                }),
            };
            return Ok((own, fetched));
        }
        Err(because(
            "no_marketplace_named",
            &[
                ("marketplace", marketplace),
                ("failures", &failures),
                ("fetched", &said(&fetched)),
            ],
        ))
    }

    /// The repositories that no other enabled plugin has than this one.
    pub fn only_of(&self, plugin: &str) -> Vec<Wanted> {
        let others = self.settings.enabled.iter();
        let others: Vec<_> = others.filter(|other| *other != plugin).cloned().collect();
        let kept = apart(&self.settings, &others, &self.root);
        let own = apart(&self.settings, &[plugin.to_owned()], &self.root).into_iter();
        own.filter(|own| kept.iter().all(|kept| kept.folder != own.folder))
            .collect()
    }

    /// Removes repositories, and notes that the plugin is gone.
    ///
    /// # Errors
    ///
    /// One could not be removed.
    pub fn uninstalled(&mut self, plugin: &str, own: &[Wanted]) -> Result<(), Trouble> {
        self.record(fields(&[("name", plugin), ("result", "uninstalled")]));
        own.iter().try_for_each(|own| fetch::discard(&own.folder))
    }
}
