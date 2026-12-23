//! Which program a name stands for.

use std::{cell::OnceCell, collections::BTreeMap};

use jarvis_tools_web::{
    alike::{matched, ratio, share},
    text::{is_printable, is_space},
};

use crate::{
    entries::Program,
    facts::{FACTS, say},
    failed::Failed,
    text::letters,
};

type Programs = BTreeMap<String, Program>;

/// The programs that may be opened: those of the settings, and the installed ones, which are read when
/// they are first needed.
pub struct Known<'a> {
    listed: &'a Programs,
    look: &'a dyn Fn() -> Programs,
    installed: OnceCell<Programs>,
}

/// The program a name stands for.
#[derive(Debug)]
pub struct Named<'a> {
    pub name: &'a str,
    pub program: &'a Program,
    /// The name is an installed program's own, which the user did not say.
    pub outside: bool,
}

impl<'a> Known<'a> {
    pub fn new(listed: &'a Programs, look: &'a dyn Fn() -> Programs) -> Self {
        Self {
            listed,
            look,
            installed: OnceCell::new(),
        }
    }

    fn installed(&self) -> &Programs {
        self.installed.get_or_init(self.look)
    }

    fn program(&self, name: &str) -> Option<(&str, &Program)> {
        let found = self.listed.get_key_value(name);
        let found = found.or_else(|| self.installed().get_key_value(name));
        found.map(|(name, program)| (&**name, program))
    }

    /// The program that `said` names, or the only one whose name is so like it that it was meant.
    pub fn find(&self, said: &str) -> Result<Named<'_>, Failed> {
        let words: Vec<_> = said
            .split(is_space)
            .filter(|word| !word.is_empty())
            .collect();
        let said = words.join(" ").to_lowercase();
        if let Some((name, program)) = self.program(&said) {
            return Ok(Named {
                name,
                program,
                outside: false,
            });
        }
        let close = self.closest(&said);
        if let [only] = close[..]
            && ratio(&said, only) >= FACTS.limits.sure
            && let Some((name, program)) = self.program(only)
        {
            return Ok(Named {
                name,
                program,
                outside: !self.listed.contains_key(only),
            });
        }
        let unknown = say("open", "unknown", &[("name", &said)]);
        if close.is_empty() {
            let tell = say("open", "tell", &[]);
            return Err(Failed::new(format!("{unknown} {tell}")));
        }
        let closest = say("open", "closest", &[("names", &close.join(", "))]);
        Err(Failed::new(format!("{unknown} {closest}")).outside(say("open", "ask_which", &[])))
    }

    /// `difflib.get_close_matches`: the names most like it, the best first.
    fn closest(&self, said: &str) -> Vec<&str> {
        let names = self.listed.keys().chain(self.installed().keys());
        let mut close: Vec<(f64, &str)> = names
            .map(|name| (ratio(name, said), &**name))
            .filter(|(alike, _)| *alike >= FACTS.limits.alike)
            .collect();
        close.sort_by(|(one, name), (other, next)| other.total_cmp(one).then(next.cmp(name)));
        close.dedup();
        close.truncate(FACTS.limits.closest);
        close.into_iter().map(|(_, name)| name).collect()
    }

    /// The installed game that the user named when `program` is only the Steam client.
    pub fn game_meant(&self, program: &Program, words: &str) -> Option<&str> {
        if !is_steam(program) {
            return None;
        }
        let games = self.installed().iter().filter(|(name, program)| {
            starts(program).starts_with(&FACTS.game_link) && is_plain(name)
        });
        said_name(words, games.map(|(name, _)| &**name))
    }
}

/// What a program is started by: the last word of its command.
fn starts(program: &Program) -> &str {
    program.command.last().map_or("", String::as_str)
}

/// Whether it is the Steam client itself.
pub fn is_steam(program: &Program) -> bool {
    let starts = starts(program);
    let starts = starts.strip_suffix(".desktop").unwrap_or(starts);
    FACTS.steam.iter().any(|steam| steam == starts)
}

/// The name that a stretch of `words` sounds most like: the one with the most letters heard, less those
/// that were not.
fn said_name<'a>(words: &str, names: impl Iterator<Item = &'a str>) -> Option<&'a str> {
    let limits = &FACTS.limits;
    let skipped = words.chars().count().saturating_sub(limits.heard);
    let newest: String = words.chars().skip(skipped).collect();
    let heard: Vec<char> = letters(&newest).chars().collect();
    let mut best = None;
    for name in names {
        let wanted: Vec<char> = letters(name).chars().collect();
        if wanted.len() < limits.letters {
            continue;
        }
        let last = heard.len().saturating_sub(wanted.len());
        for start in 0..=last {
            let stretch = &heard[start..heard.len().min(start + wanted.len())];
            let same = matched(stretch, &wanted);
            if share(same, stretch.len() + wanted.len()) >= limits.sounds_like {
                best = best.max(Some((2 * same - wanted.len(), name)));
            }
        }
    }
    best.map(|(_, name)| name)
}

/// Whether Jarvis's own text may hold a name: it has no markup and nothing hidden.
fn is_plain(name: &str) -> bool {
    name.chars()
        .all(|c| is_printable(c) && !"<>[]{}`\\".contains(c))
}

#[cfg(test)]
mod tests {
    use super::said_name;

    #[test]
    fn a_name_is_known_by_its_sound_and_the_closest_one_wins() {
        let names = ["open harbor story", "open harbor", "go"];
        let said = |words| said_name(words, names.into_iter());
        assert_eq!(
            said("please start open harbor storey"),
            Some("open harbor story")
        );
        assert_eq!(said("openharbor please"), Some("open harbor"));
        assert_eq!(said("go and look at the weather"), None); // too short to tell by sound
        assert_eq!(said(""), None);
    }

    /// Each of them is compared with every game, so of very many only the newest are.
    #[test]
    fn only_the_newest_of_long_words_are_compared() {
        let said = |words: &str| said_name(words, ["open harbor story"].into_iter());
        let talk = "talk ".repeat(4000);
        assert!(said(&format!("{talk}open harbor story")).is_some());
        assert!(said(&format!("open harbor story{talk}")).is_none());
    }
}
