//! Reads a command line as Python's `argparse` did, and says what is wrong with one in its words.
//!
//! An option may be cut short as long as only one begins so, and `--limit=3` is `--limit 3`. Unlike
//! there, words fill their places wherever they stand between the options.

use std::{borrow::Cow, iter::Peekable, ptr, slice};

use jarvis_settings::words::quoted;
use serde_json::{Map, Value};

use crate::{Argument, Command, LINE, Takes, values};

/// What a line asks for.
pub enum Read<'a> {
    /// No command, and nothing else either.
    Nothing,
    /// The help page of these: of `jarvisctl`, of a command, or of its action.
    Page(Vec<&'static str>),
    Version,
    /// `-p` with its words.
    Print(Cow<'a, str>),
    Command(Asked<'a>),
}

/// What is wrong with a line, and whose usage helps: a command's, its action's, or that of all.
#[derive(Debug, PartialEq)]
pub struct Wrong {
    pub at: Vec<&'static str>,
    pub why: String,
}

/// What was given for an argument, by its first name.
type Given<'a> = Vec<(&'static str, Option<Cow<'a, str>>)>;

/// A command with what was given for it. Each value is right as far as the line can tell.
pub struct Asked<'a> {
    pub command: &'static str,
    /// For a command that has some.
    pub action: Option<&'static str>,
    of: &'static Command,
    given: Given<'a>,
}

/// The words that are left.
type Words<'w, 'a> = Peekable<slice::Iter<'w, &'a str>>;

/// Whether a word asks for the answer for an agent.
pub fn is_agent(word: &str) -> bool {
    LINE.agent.options.iter().any(|option| option == word)
}

/// The options and places of one part of the line: of `jarvisctl`, of a command or an action.
struct Part<'a> {
    at: Vec<&'static str>,
    takes: Vec<&'static Argument>,
    given: Given<'a>,
    /// Words that nothing takes.
    unknown: Vec<&'a str>,
}

/// What an option turned out to be.
enum Known {
    Help,
    One(&'static Argument),
}

/// Why the rest of a line is not read.
enum Ends<'a> {
    Wrong(Wrong),
    /// Something that needs no more of it.
    Read(Read<'a>),
}

impl<'a> Part<'a> {
    fn new(at: Vec<&'static str>, takes: &'static [Argument]) -> Self {
        Self {
            at,
            takes: takes.iter().chain([&LINE.agent]).collect(),
            given: Vec::new(),
            unknown: Vec::new(),
        }
    }

    fn wrong(&self, why: String) -> Ends<'a> {
        Ends::Wrong(Wrong {
            at: self.at.clone(),
            why,
        })
    }

    fn wrong_with(&self, argument: &Argument, why: &str) -> Ends<'a> {
        self.wrong(format!("argument {}: {why}", argument.called()))
    }

    /// Whether a word is a value, though it may begin as an option: a number below zero, a lone
    /// dash, or a text with a space that is no option with its value.
    fn is_value(&self, word: &str) -> bool {
        let Some(rest) = word.strip_prefix('-') else {
            return true;
        };
        let number = rest.strip_prefix('.').unwrap_or(rest);
        if rest.is_empty() || number.starts_with(|one: char| one.is_ascii_digit()) {
            return true;
        }
        let takes = |option: &str| {
            let known = self.known(option).ok().flatten();
            matches!(known, Some(Known::One(one)) if one.takes.is_some())
        };
        let with = word
            .split_once('=')
            .is_some_and(|(option, _)| takes(option));
        rest.contains(' ') && !with && !word.get(..2).is_some_and(takes)
    }

    /// The option that a word begins. `None` for one that is not known.
    fn known(&self, option: &str) -> Result<Option<Known>, Ends<'a>> {
        const HELP: [&str; 2] = ["-h", "--help"];
        let own = self.takes.iter().flat_map(|one| {
            let names = one.options.iter();
            names.map(|name| (&**name, *one))
        });
        if HELP.contains(&option) {
            return Ok(Some(Known::Help));
        }
        if let Some((_, one)) = own.clone().find(|(name, _)| *name == option) {
            return Ok(Some(Known::One(one)));
        }
        if !option.starts_with("--") {
            return Ok(None);
        }
        let begun: Vec<_> = own.filter(|(name, _)| name.starts_with(option)).collect();
        let is_help = "--help".starts_with(option);
        match &begun[..] {
            [] => Ok(is_help.then_some(Known::Help)),
            [(_, one), rest @ ..]
                if !is_help && rest.iter().all(|(_, two)| ptr::eq(*two, *one)) =>
            {
                Ok(Some(Known::One(one)))
            }
            _ => {
                let mut names: Vec<_> = begun.iter().map(|(name, _)| *name).collect();
                if is_help {
                    names.insert(0, "--help");
                }
                let names = names.join(", ");
                Err(self.wrong(format!("ambiguous option: {option} could match {names}")))
            }
        }
    }

    /// Reads an option, with its value. `false` for one that is not known.
    fn option(&mut self, word: &'a str, rest: &mut Words<'_, 'a>) -> Result<bool, Ends<'a>> {
        let (option, with) = match word.split_once('=') {
            Some((option, value)) => (option, Some(value)),
            None => (word, None),
        };
        let (known, with) = match self.known(option)? {
            Some(known) => (known, with),
            // As in `-pTEXT`.
            None => match word.split_at_checked(2) {
                Some((short, value)) if !word.starts_with("--") && !value.is_empty() => {
                    match self.known(short)? {
                        Some(known) => (known, Some(value)),
                        None => return Ok(false),
                    }
                }
                _ => return Ok(false),
            },
        };
        let one = match known {
            Known::Help => return Err(Ends::Read(Read::Page(self.at.clone()))),
            Known::One(one) => one,
        };
        if one.version {
            return Err(Ends::Read(Read::Version));
        }
        let mut next = || rest.next_if(|word| self.is_value(word)).copied();
        let value = match (one.takes, with) {
            (None, None) => None,
            (None, Some(value)) => {
                let why = format!("ignored explicit argument {}", quoted(value));
                return Err(self.wrong_with(one, &why));
            }
            (Some(_), Some(value)) => Some(value),
            (Some(Takes::One), None) => match next() {
                None => return Err(self.wrong_with(one, "expected one argument")),
                value => value,
            },
            (Some(_), None) => Some(next().unwrap_or_default()),
        };
        self.give(one, value)?;
        Ok(true)
    }

    /// Takes a value for an argument, once it is right.
    fn give(&mut self, one: &'static Argument, value: Option<&'a str>) -> Result<(), Ends<'a>> {
        let excludes = |two: &&&Argument| one.one_of.is_some() && two.one_of == one.one_of;
        let others = self.takes.iter().filter(excludes);
        let given = others.filter(|two| !ptr::eq(**two, one) && was(two.key(), &self.given));
        if let Some(two) = given.clone().next() {
            let why = format!("not allowed with argument {}", two.called());
            return Err(self.wrong_with(one, &why));
        }
        let value = value
            .map(|value| values::read(&one.kind, value))
            .transpose();
        let value = value.map_err(|why| self.wrong_with(one, &why))?;
        if let Some(value) = &value
            && !one.allows(value)
        {
            let choices: Vec<_> = one.choices.iter().map(|choice| quoted(choice)).collect();
            let why = format!(
                "invalid choice: {} (choose from {})",
                quoted(value),
                choices.join(", ")
            );
            return Err(self.wrong_with(one, &why));
        }
        self.given.push((one.key(), value));
        Ok(())
    }

    /// Reads a word by its place.
    fn place(&mut self, word: &'a str) -> Result<(), Ends<'a>> {
        let mut places = self.takes.iter().filter(|one| one.options.is_empty());
        let next = places.find(|one| one.takes == Some(Takes::Any) || !was(one.key(), &self.given));
        match next {
            Some(one) => self.give(one, Some(word)),
            None => {
                self.unknown.push(word);
                Ok(())
            }
        }
    }

    /// Reads all that is left.
    fn read(&mut self, mut rest: Words<'_, 'a>) -> Result<(), Ends<'a>> {
        while let Some(word) = rest.next() {
            if *word == "--" {
                return rest.try_for_each(|word| self.place(word));
            }
            if self.is_value(word) {
                self.place(word)?;
            } else if !self.option(word, &mut rest)? {
                self.unknown.push(word);
            }
        }
        Ok(())
    }

    /// Sees that all that has to be there is, and that every word was of use.
    fn whole(self) -> Result<Given<'a>, Ends<'a>> {
        let missing = self.takes.iter().filter(|one| one.is_needed());
        let missing = missing.filter(|one| !was(one.key(), &self.given));
        let missing: Vec<_> = missing.map(|one| one.called()).collect();
        self.has_all(&missing)?;
        match &self.unknown[..] {
            [] => Ok(self.given),
            words => Err(self.wrong(format!("unrecognized arguments: {}", words.join(" ")))),
        }
    }

    fn has_all(&self, missing: &[String]) -> Result<(), Ends<'a>> {
        if missing.is_empty() {
            return Ok(());
        }
        let missing = missing.join(", ");
        Err(self.wrong(format!("the following arguments are required: {missing}")))
    }
}

fn was(name: &str, given: &Given<'_>) -> bool {
    given.iter().any(|(one, _)| *one == name)
}

/// Reads a line.
///
/// # Errors
///
/// It is not one that `jarvisctl` takes.
pub fn read<'a>(words: &[&'a str]) -> Result<Read<'a>, Wrong> {
    match read_all(words) {
        Ok(read) | Err(Ends::Read(read)) => Ok(read),
        Err(Ends::Wrong(why)) => Err(why),
    }
}

fn read_all<'a>(words: &[&'a str]) -> Result<Read<'a>, Ends<'a>> {
    let mut words = words.iter().peekable();
    let mut all = Part::new(Vec::new(), &LINE.arguments);
    let Some(name) = first(&mut all, &mut words)? else {
        let given = all.whole()?;
        let print = given.into_iter().rev().find(|(name, _)| *name == "-p");
        let print = print.and_then(|(_, words)| words);
        return Ok(print.map_or(Read::Nothing, Read::Print));
    };
    let mut named = LINE.groups.iter().flat_map(|group| &group.commands);
    let names = named.clone().map(|(name, _)| &**name);
    let Some((name, command)) = named.find(|(one, _)| one == name) else {
        let near = near(name, names.clone());
        let near = near.map_or(String::new(), |near| {
            format!(", maybe you meant {}?", quoted(near))
        });
        return Err(all.wrong(not_among("<command>", name, &near, names)));
    };
    let mut part = Part::new(vec![name], &command.arguments);
    part.unknown.append(&mut all.unknown);
    let (mut of, mut action) = (command, None);
    if let Some(actions) = &command.actions {
        let Some(word) = first(&mut part, &mut words)? else {
            part.has_all(slice::from_ref(&actions.shown))?;
            return Ok(Read::Nothing);
        };
        let names = actions.of.iter().map(|(name, _)| &**name);
        let Some((one, found)) = actions.of.iter().find(|(one, _)| one == word) else {
            return Err(part.wrong(not_among(&actions.shown, word, "", names)));
        };
        (of, action) = (found, Some(&**one));
        let unknown = part.unknown;
        part = Part::new(vec![name, one], &found.arguments);
        part.unknown = unknown;
    }
    part.read(words)?;
    let mut given = part.whole()?;
    given.retain(|(name, _)| !is_agent(name));
    if name == "help" {
        return Ok(Read::Page(Vec::new()));
    }
    Ok(Read::Command(Asked {
        command: name,
        action,
        of,
        given,
    }))
}

/// The word that names a command or an action, after the options before it.
fn first<'a>(part: &mut Part<'a>, words: &mut Words<'_, 'a>) -> Result<Option<&'a str>, Ends<'a>> {
    while let Some(word) = words.next() {
        if part.is_value(word) {
            return Ok(Some(word));
        }
        if *word != "--" && !part.option(word, words)? {
            part.unknown.push(word);
        }
    }
    Ok(None)
}

fn not_among<'n>(
    what: &str,
    word: &str,
    near: &str,
    names: impl Iterator<Item = &'n str>,
) -> String {
    let names: Vec<_> = names.map(quoted).collect();
    let (word, names) = (quoted(word), names.join(", "));
    format!("argument {what}: invalid choice: {word}{near} (choose from {names})")
}

/// The name that a mistyped one is most like, if any is much like it, as `difflib` has it.
fn near<'n>(word: &str, names: impl Iterator<Item = &'n str>) -> Option<&'n str> {
    const LIKE: f64 = 0.6;
    let word: Vec<char> = word.chars().collect();
    let rated = names.map(|name| {
        let letters: Vec<char> = name.chars().collect();
        let same = 2.0 * same_letters(&letters, &word) as f64;
        (same / (letters.len() + word.len()) as f64, name)
    });
    let best = rated
        .filter(|(like, _)| *like >= LIKE)
        .max_by(|one, two| one.0.total_cmp(&two.0).then_with(|| one.1.cmp(two.1)));
    best.map(|(_, name)| name)
}

/// How many letters are in the longest part that both have, and in such parts before and after it.
fn same_letters(one: &[char], two: &[char]) -> usize {
    let (mut long, mut at) = (0, (0, 0));
    for first in 0..one.len() {
        for second in 0..two.len() {
            let pairs = one[first..].iter().zip(&two[second..]);
            let same = pairs.take_while(|(left, right)| left == right).count();
            if same > long {
                (long, at) = (same, (first, second));
            }
        }
    }
    if long == 0 {
        return 0;
    }
    let (first, second) = at;
    long + same_letters(&one[..first], &two[..second])
        + same_letters(&one[first + long..], &two[second + long..])
}

impl<'a> Asked<'a> {
    /// The command with what was given for it. `None` for a line that asks for anything else, or is
    /// wrong.
    pub fn read(words: &[&'a str]) -> Option<Self> {
        match read(words) {
            Ok(Read::Command(asked)) => Some(asked),
            _ => None,
        }
    }

    /// The command `name` with nothing given for it.
    ///
    /// # Panics
    ///
    /// There is no such command.
    pub fn bare(name: &'static str) -> Self {
        let of = LINE.command(name);
        Self {
            command: name,
            action: None,
            of: of.expect("the program names commands that the contract has"),
            given: Vec::new(),
        }
    }

    /// The name that the values of an option are kept by.
    fn key<'n>(&self, option: &'n str) -> &'n str {
        let mut arguments = self.of.arguments.iter();
        let known = arguments.find(|one| one.options.iter().any(|name| name == option));
        known.map_or(option, Argument::key)
    }

    pub fn has(&self, option: &str) -> bool {
        was(self.key(option), &self.given)
    }

    /// The value of an option: the last one, as Python takes it.
    pub fn value(&self, option: &str) -> Option<&str> {
        let option = self.key(option);
        let mut given = self.given.iter().rev();
        given.find(|(name, _)| *name == option)?.1.as_deref()
    }

    /// The whole number an option has, given or not. `None` when it has none.
    pub fn number(&self, option: &str) -> Option<i64> {
        if let Some(given) = self.value(option) {
            return given.parse().ok();
        }
        let mut arguments = self.of.arguments.iter();
        let known = arguments.find(|one| one.options.iter().any(|name| name == option))?;
        known.default.as_ref()?.as_i64()
    }

    /// All the values of an option, or the words in a place that takes several.
    pub fn values(&self, option: &str) -> Vec<&str> {
        let option = self.key(option);
        let given = self.given.iter().filter(|(name, _)| *name == option);
        given.filter_map(|(_, value)| value.as_deref()).collect()
    }

    /// Whether any option but the one for an agent is given.
    pub fn is_bare(&self) -> bool {
        self.given.is_empty()
    }

    /// Each argument by its name, for a program that has not read the line: what was given, else its
    /// default, else nothing, `false` for an option without a value, or an empty list.
    pub fn by_name(&self) -> Map<String, Value> {
        let value = |one: &Argument| {
            let mut values = self.values(one.key()).into_iter();
            match one.takes {
                None => self.has(one.key()).into(),
                Some(Takes::Any) => values.map(|value| one.typed(value)).collect(),
                Some(_) => match values.next_back() {
                    Some(value) => one.typed(value),
                    None => one.default.clone().unwrap_or_default(),
                },
            }
        };
        let arguments = self.of.arguments.iter();
        arguments.map(|one| (one.attribute(), value(one))).collect()
    }

    /// The options as they were given, each in one word and in full: `--port=8765`.
    pub fn in_full(&self) -> Vec<String> {
        let given = self.given.iter();
        let whole = given.map(|(name, value)| match value {
            Some(value) => format!("{name}={value}"),
            None => (*name).to_owned(),
        });
        whole.collect()
    }

    /// What this command takes.
    pub fn arguments(&self) -> &'static [Argument] {
        &self.of.arguments
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn wrong(line: &str) -> String {
        let words: Vec<_> = line.split(' ').collect();
        match read(&words) {
            Err(Wrong { at, why }) => format!("{}: {why}", at.join(" ")),
            Ok(_) => "right".into(),
        }
    }

    fn asked<'a>(words: &[&'a str]) -> Asked<'a> {
        Asked::read(words).unwrap_or_else(|| panic!("{words:?}"))
    }

    /// Each as Python's `argparse` said it, which put what is not known down to `jarvisctl` itself.
    #[test]
    fn what_is_wrong_with_a_line_is_said_as_argparse_says_it() {
        for (line, why) in [
            (
                "logs --level bad",
                "logs: argument --level: invalid choice: 'bad' (choose from 'debug', 'info', 'warning', 'error', 'critical')",
            ),
            (
                "logs --limit x",
                "logs: argument --limit: invalid int value: 'x'",
            ),
            (
                "logs --file=yes",
                "logs: argument --files: ignored explicit argument 'yes'",
            ),
            (
                "logs --limit",
                "logs: argument --limit: expected one argument",
            ),
            (
                "logs --limit --files",
                "logs: argument --limit: expected one argument",
            ),
            (
                "logs --since soon",
                "logs: argument --since: --since takes a number and a unit, like 30m, 2h or 1d, not 'soon'",
            ),
            (
                "speech-test record --count 0",
                "speech-test: argument --count: not a count of at least 1: '0'",
            ),
            (
                "speech-test record --count -2",
                "speech-test: argument --count: not a count of at least 1: '-2'",
            ),
            (
                "speech-test record --count many",
                "speech-test: argument --count: not a count of at least 1: 'many'",
            ),
            ("logs a b", "logs: unrecognized arguments: a b"),
            ("--foo status", "status: unrecognized arguments: --foo"),
            (
                "speed 9",
                "speed: argument value: a speed from 0.5 to 3, such as 1.25",
            ),
            (
                "speed -1",
                "speed: argument value: a speed from 0.5 to 3, such as 1.25",
            ),
            (
                "speed nan",
                "speed: argument value: a speed from 0.5 to 3, such as 1.25",
            ),
            (
                "tools a b",
                "tools: argument setting: invalid choice: 'b' (choose from 'on', 'off', 'default')",
            ),
            (
                "pc-audio --apps x --all-output",
                "pc-audio: argument --all-output: not allowed with argument --apps",
            ),
            (
                "pc-audio --apps ,",
                "pc-audio: argument --apps: name at least one app and no empty names (to hear all PC audio use --all-output)",
            ),
            (
                "wake --words a,.onnx",
                "wake: argument --words: name at least one wake word model and no empty names",
            ),
            (
                "memory --unused 0",
                "memory: argument --unused: '0' is not a number of days, one or more",
            ),
            (
                "setup --strata x",
                "setup: ambiguous option: --strata could match --strata-home, --strata-components-parent, --strata-vram-reserve-mib",
            ),
            (
                "forget",
                "forget: the following arguments are required: --everything",
            ),
            (
                "archive",
                "archive: the following arguments are required: ZIP",
            ),
            (
                "webchat",
                "webchat: the following arguments are required: <action>",
            ),
            (
                "webchat tier",
                "webchat tier: the following arguments are required: --state-dir, tier, account",
            ),
            (
                "webchat tier x y",
                "webchat tier: argument tier: invalid choice: 'x' (choose from 'T0', 'T1', 'T2', 'T3')",
            ),
            (
                "speech-test record --count 0",
                "speech-test: argument --count: not a count of at least 1: '0'",
            ),
        ] {
            assert_eq!(wrong(line), why, "{line}");
        }
        let typed = wrong("statu");
        let begins = ": argument <command>: invalid choice: 'statu', maybe you meant 'status'? (choose from 'status', ";
        assert!(typed.starts_with(begins), "{typed}");
        assert!(wrong("zzz").contains("invalid choice: 'zzz' (choose from "));
    }

    #[test]
    fn a_line_is_read_however_it_is_written() {
        let logs = asked(&["--agent", "logs", "--lev", "INFO", "--limit= 03", "--fi"]);
        assert_eq!(
            (logs.command, logs.value("--level")),
            ("logs", Some("info"))
        );
        assert_eq!(logs.number("--limit"), Some(3));
        assert!(logs.has("--files") && !logs.has("--follow") && !logs.is_bare());
        assert!(asked(&["logs", "--agent-format"]).is_bare());

        let memory = asked(&["memory", "forget", "1", "--yes", "2"]);
        assert_eq!(
            (memory.values("values"), memory.has("--yes")),
            (vec!["1", "2"], true)
        );
        let text = asked(&["say", "--wav", "a b", "--", "-5 --words"]);
        assert_eq!(
            (text.value("text"), text.value("--wav")),
            (Some("-5 --words"), Some("a b"))
        );
        let text = asked(&["say", "- a list", "--wav", "x"]);
        assert_eq!(text.value("text"), Some("- a list"));
        let last = asked(&["speed", "1.5"]);
        assert_eq!((last.value("value"), last.action), (Some("1.5"), None));

        let site = asked(&[
            "webchat",
            "--agent",
            "tier",
            "T1",
            "--state-dir",
            "/s",
            "me",
        ]);
        assert_eq!(
            (site.action, site.value("account")),
            (Some("tier"), Some("me"))
        );
        let apps = asked(&["pc-audio", "--apps", " a , b"]);
        assert_eq!(apps.value("--apps"), Some("a,b"));
        let words = asked(&["wake", "--words", "one.onnx, two"]);
        assert_eq!(words.value("--words"), Some("one,two"));
    }

    #[test]
    fn a_line_is_told_to_another_program_by_name_or_in_full() {
        let say = asked(&["say", "--wav", "a b", "--speed", "1"]);
        assert_eq!(
            Value::Object(say.by_name()),
            serde_json::json!({"text": null, "text_file": null, "wav": "a b", "timings": null,
                "voice": null, "speed": 1.0, "force": false})
        );
        let record = asked(&["speech-test", "record"]).by_name();
        assert_eq!(
            (&record["count"], &record["scores"]),
            (&40.into(), &serde_json::json!([]))
        );

        let line = [
            "webchat",
            "serve",
            "--state",
            "x y",
            "--port=80",
            "--https",
            "--slots",
            " 2 ",
        ];
        assert_eq!(
            asked(&line).in_full(),
            ["--state-dir=x y", "--port=80", "--https", "--slots=2"]
        );
    }

    #[test]
    fn a_page_the_version_and_a_request_are_no_command() {
        let page = |words: &[&str]| match read(words) {
            Ok(Read::Page(of)) => of.join(" "),
            _ => "none".into(),
        };
        for (words, of) in [
            (&["help"][..], ""),
            (&["-h"], ""),
            (&["--he"], ""),
            (&["logs", "--limit", "3", "--help"], "logs"),
            (&["webchat", "-h"], "webchat"),
            (&["webchat", "allow", "--agent", "--help"], "webchat allow"),
        ] {
            assert_eq!(page(words), of, "{words:?}");
        }
        assert!(matches!(read(&["--vers"]), Ok(Read::Version)));
        assert!(matches!(read(&[]), Ok(Read::Nothing)));
        assert!(matches!(read(&["--agent"]), Ok(Read::Nothing)));
        for (words, text) in [
            (&["-p"][..], ""),
            (&["-pa b"], "a b"),
            (&["--print=a"], "a"),
            (&["-p", "a b"], "a b"),
            (&["-p", "-5"], "-5"),
        ] {
            let Ok(Read::Print(given)) = read(words) else {
                panic!("{words:?}");
            };
            assert_eq!(given, text);
        }
    }

    #[test]
    fn a_span_is_a_number_and_a_unit() {
        for (span, seconds) in [
            ("30m", Some(1800)),
            (" 1 D ", Some(86_400)),
            ("2h", Some(7200)),
        ] {
            assert_eq!(crate::seconds(span), seconds);
        }
        for span in [
            "",
            "0s",
            "-1h",
            "5",
            "h",
            "1.5h",
            "99999999999999999d",
            "\u{661}h",
        ] {
            assert_eq!(crate::seconds(span), None, "{span}");
        }
    }
}
