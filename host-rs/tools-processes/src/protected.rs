//! Which processes are never stopped: what the desktop, the login and Jarvis itself run on.

use std::collections::HashMap;

use jarvis_tools_desktop::text::folded;
use unicode_properties::{GeneralCategory, UnicodeGeneralCategory as _};

use crate::{
    facts::FACTS,
    table::{Process, Table},
};

/// The compositor, whose starters hold the session.
const COMPOSITOR: &str = "hyprland";

pub struct Protection<'a> {
    table: &'a Table,
    user: u32,
    /// Processes protected for their place in the tree: Jarvis's and the session's.
    placed: HashMap<u32, &'static str>,
}

impl<'a> Protection<'a> {
    /// `own` are Jarvis's processes. What they run inside of is protected with them.
    pub fn new(table: &'a Table, user: u32, own: &[u32]) -> Self {
        let rules = &FACTS.protected.rules;
        let mut placed = HashMap::new();
        for pid in own.iter().flat_map(|pid| table.chain(*pid)) {
            placed.insert(pid, rules.jarvis.as_str());
        }
        for process in table
            .iter()
            .filter(|one| folded(&one.command) == COMPOSITOR)
        {
            for pid in table.chain(process.parent) {
                placed.entry(pid).or_insert(&rules.session);
            }
        }
        Self {
            table,
            user,
            placed,
        }
    }

    /// Why a process may never be stopped, or nothing when it may.
    pub fn of(&self, process: &Process) -> Option<&'static str> {
        self.by_kind(process)
            .or_else(|| self.by_place(process))
            .or_else(|| self.by_name(process))
            .or_else(|| self.by_silence(process))
    }

    /// For a command line that hangs: it could be a login's shell, or have a protected name.
    fn by_silence(&self, process: &Process) -> Option<&'static str> {
        let hangs = self.table.arguments(process.pid).is_none();
        hangs.then_some(&FACTS.protected.rules.unread)
    }

    /// For what it is and who started it.
    fn by_kind(&self, process: &Process) -> Option<&'static str> {
        let rules = &FACTS.protected.rules;
        if process.pid == 1 {
            return Some(&rules.init);
        }
        if process.kernel {
            return Some(&rules.kernel);
        }
        if !process.is_of(self.user) {
            return Some(&rules.other_user);
        }
        let own = |parent: &Process| parent.is_of(self.user);
        let foreign = process.parent > 0 && !self.table.get(process.parent).is_some_and(own);
        foreign.then_some(&rules.foreign_parent)
    }

    /// For where it sits in the session.
    fn by_place(&self, process: &Process) -> Option<&'static str> {
        let protected = &FACTS.protected;
        if let Some(why) = self.placed.get(&process.pid) {
            return Some(why);
        }
        let arguments = self.table.arguments(process.pid).unwrap_or_default();
        if arguments
            .first()
            .is_some_and(|first| first.starts_with('-'))
        {
            return Some(&protected.rules.login_shell);
        }
        let unit = self.table.unit(process.pid);
        if is_session(&unit) {
            return Some(&protected.rules.session_scope);
        }
        let known = protected.units.iter().find(|(name, _)| *name == unit);
        known.map(|(_, why)| why.as_str())
    }

    /// For its program's name, whole or cut by the kernel.
    fn by_name(&self, process: &Process) -> Option<&'static str> {
        let protected = &FACTS.protected;
        let known = |name: &str| {
            let programs = protected.programs.iter().find(|(known, _)| known == name);
            let mut beginnings = protected.beginnings.iter();
            programs.or_else(|| beginnings.find(|(start, _)| name.starts_with(start)))
        };
        let names = self.table.names(process);
        let found = names.iter().find_map(|name| known(&folded(name)));
        let command = folded(&process.command);
        let cut = command.chars().count() == FACTS.limits.command;
        let longer = || {
            let mut programs = protected.programs.iter();
            programs.find(|(known, _)| cut && known.starts_with(&command))
        };
        found.or_else(longer).map(|(_, why)| why.as_str())
    }
}

/// Whether it is a digit of any script, as Python takes them: what is protected is never less.
fn is_digit(c: char) -> bool {
    c.general_category() == GeneralCategory::DecimalNumber
}

/// Whether a unit is a login's own scope, `session-<number>.scope`.
fn is_session(unit: &str) -> bool {
    let number = unit
        .strip_prefix("session-")
        .and_then(|rest| rest.strip_suffix(".scope"));
    number.is_some_and(|number| !number.is_empty() && number.chars().all(is_digit))
}
