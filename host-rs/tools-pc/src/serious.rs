//! Which shell commands are serious: refused unless the user asked for them (ADR 0033).
//!
//! One is serious that raises rights, powers off, ends a session or other programs, deletes widely,
//! publishes, changes git's own files, runs code or a download it was handed, or runs Jarvis's own
//! command for more than a report. Every simple command is judged: in lists, substitutions and
//! blocks, after a wrapper or a package runner, and in a command line that is one word of another.
//! What cannot be read for certain is serious. It is a safety net and not the boundary: the sandbox
//! limits a command whatever this says.

use std::{
    cell::Cell,
    collections::{BTreeMap, HashMap, HashSet},
    sync::LazyLock,
};

use regex::Regex;
use serde::Deserialize;

use crate::{
    path::{last, parts},
    words::{Token, Word, simple_commands, substitutions, tokens},
};

type Set = HashSet<String>;
/// Why a command is serious, in a few words.
type Why = &'static str;

static TABLES: LazyLock<Tables> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/serious.json"))
        .expect("contracts/serious.json holds every table")
});

#[derive(Deserialize)]
struct Tables {
    limits: Limits,
    names: Names,
    options: HashMap<String, Options>,
    /// Package runners, with the subcommands that any command follows.
    run_verbs: HashMap<String, Set>,
    why: Reasons,
}

/// An interpreter's options, as its own help lists them.
#[derive(Deserialize)]
struct Options {
    /// They hand it code as text.
    code: Set,
    /// With a value: the rest of the word, or the next word.
    valued: Set,
    /// With a value that is only ever the rest of the word.
    #[serde(default)]
    joined: Set,
    /// With a value that is the next letter of the word.
    #[serde(default)]
    letter: Set,
    /// They say what runs in place of a script.
    #[serde(default)]
    runs: Set,
}

/// What an interpreter's option does.
#[derive(PartialEq)]
enum Does<'a> {
    Nothing,
    HandsCode,
    /// With the value attached to it.
    Runs(&'a str),
    /// Its value is the next word.
    TakesNext,
}

#[derive(Deserialize)]
struct Limits {
    /// Simple commands and command lines judged for one command.
    steps: u32,
    /// How deep they may lie in one another.
    depth: u32,
}

#[derive(Deserialize)]
struct Names {
    /// They start the command after them.
    wrappers: Set,
    shells: Set,
    interpreters: Set,
    /// What they run may be an address, and a `data:` one is the code itself.
    runs_addresses: Set,
    asks_about: Set,
    awks: Set,
    keywords: Vec<String>,
    rights: Set,
    power: Set,
    power_verbs: Set,
    buses: Set,
    disks: Set,
    ends: Set,
    hyprland_ends: Set,
    publishers: Set,
    publish_verbs: Set,
    pushers: Set,
    push_verbs: Set,
    git_valued: Set,
    git_config_reads: Set,
    git_by_arguments: Set,
    jarvis: Set,
    jarvis_door: Set,
    jarvis_files: Vec<String>,
    jarvis_reports: Set,
    jarvis_commands: Set,
    jarvis_client_commands: Set,
    jarvis_starters: Set,
    strict_runners: Set,
    python_runners: Set,
    starts_commands: Set,
    runner_flags: Set,
    sources: Set,
    /// Beside `-c`; `-C` is fish's.
    shell_code: Set,
    shell_valued: Set,
    find_runs: Set,
    find_writes: Set,
    by_arguments: Set,
}

#[derive(Deserialize)]
struct Reasons {
    unreadable: String,
    download: String,
    here_string: String,
    git_files: String,
    xargs: String,
    shell_input: String,
    awk: String,
    code: String,
    code_input: String,
    request: String,
    jarvis: String,
    rights: String,
    power: String,
    session: String,
    disks: String,
    ends: String,
    system: String,
    folders: String,
    found: String,
    overwrites: String,
    permissions: String,
    github: String,
    package: String,
    push: String,
    lost: String,
    branch: String,
    git_config: String,
}

fn pattern(text: &str) -> Regex {
    Regex::new(text).expect("a fixed pattern")
}

/// A letter, number or `_` on neither side.
static FETCHES: LazyLock<Regex> =
    LazyLock::new(|| pattern(r"(?:^|[^\p{L}\p{N}_])(?:curl|wget)(?:$|[^\p{L}\p{N}_])"));
static INTO_RUNNER: LazyLock<Regex> = LazyLock::new(|| {
    let names = &TABLES.names;
    let runners: Vec<&str> = names
        .shells
        .iter()
        .chain(&names.interpreters)
        .map(|name| &**name)
        .collect();
    pattern(&format!(
        r"\|[\s\x1c-\x1f]*(?:sudo[\s\x1c-\x1f]+)?(?:env[\s\x1c-\x1f]+)?(?:[^\s\x1c-\x1f]*/)?(?:{})(?:$|[^\p{{L}}\p{{N}}_])",
        runners.join("|")
    ))
});
/// A word of its own, or the value of an option. Blanks before it and the case do not matter.
static CODE_ADDRESS: LazyLock<Regex> =
    LazyLock::new(|| pattern(r"^(?:--?[^=]*=|-[A-Za-z])?[\x00-\x20]*[Dd][Aa][Tt][Aa]:"));
static ASSIGNMENT: LazyLock<Regex> = LazyLock::new(|| pattern(r"^[A-Za-z_][A-Za-z0-9_]*\+?="));
static VERSION: LazyLock<Regex> = LazyLock::new(|| pattern(r"[0-9.]+[td]*(\n?)$"));
static POWERS: LazyLock<Regex> = LazyLock::new(|| {
    pattern(concat!(
        r"(?:reboot|poweroff|halt|kexec|suspend|hibernate)(?:\.target)?\n?$",
        r"|^(?:Reboot|PowerOff|Halt|Suspend|Hibernate)\n?$",
    ))
});
/// Omarchy's own commands that change the system.
static OMARCHY: LazyLock<Regex> = LazyLock::new(|| {
    pattern(r"^omarchy-(?:system|remove|pkg-remove|reinstall|update|[^\n]*-reset)")
});

/// Why `command` is serious, or nothing.
///
/// The caller refuses a command of more than 1,000 characters first, as Python's tools do by their
/// schemas (`MAX_COMMAND`). `limits.steps` counts the judgements, not the work in each, which grows
/// with the length of the command.
pub fn serious_command(command: &str) -> Option<Why> {
    let judge = Judge {
        tables: &TABLES,
        steps: Cell::new(TABLES.limits.steps),
        depth: Cell::new(TABLES.limits.depth),
    };
    judge.line(command)
}

struct Judge {
    tables: &'static Tables,
    steps: Cell<u32>,
    depth: Cell<u32>,
}

fn is_line(text: &str) -> bool {
    text.contains([' ', '\t', '\n', ';', '|', '&'])
}

fn texts(words: &[Word]) -> Vec<&str> {
    words.iter().map(|word| &*word.text).collect()
}

fn any(set: &Set, words: &[&str]) -> bool {
    words.iter().any(|word| set.contains(*word))
}

fn has(words: &[&str], wanted: &[&str]) -> bool {
    words.iter().any(|word| wanted.contains(word))
}

fn is_changed(word: &Word) -> bool {
    word.expanded || word.globbed
}

/// `python3.14t` is `python`.
fn interpreter(name: &str) -> String {
    VERSION.replace(name, "$1").into_owned()
}

impl Judge {
    /// Judges inside one more level. What nests too deep, or is too long, is not read.
    fn deeper(&self, judged: impl FnOnce() -> Option<Why>) -> Option<Why> {
        if self.steps.get() == 0 || self.depth.get() == 0 {
            return Some(&self.tables.why.unreadable);
        }
        self.steps.set(self.steps.get() - 1);
        self.depth.set(self.depth.get() - 1);
        let why = judged();
        self.depth.set(self.depth.get() + 1);
        why
    }

    /// A whole command line.
    fn line(&self, command: &str) -> Option<Why> {
        self.deeper(|| {
            let why = &self.tables.why;
            if FETCHES.is_match(command)
                && (INTO_RUNNER.is_match(command)
                    || ["<(", "$(", "`"].iter().any(|some| command.contains(some)))
            {
                return Some(&*why.download);
            }
            if command.contains("<<<") {
                return Some(&why.here_string);
            }
            let (Some(inner), Ok(tokens)) = (substitutions(command), tokens(command)) else {
                return Some(&why.unreadable);
            };
            let git_files = tokens.iter().any(
                |token| matches!(token, Token::Word(word) if parts(&word.text).contains(&".git")),
            );
            let mut inner = inner.into_iter();
            inner
                .find_map(|command| self.line(command))
                .or_else(|| git_files.then_some(&*why.git_files))
                .or_else(|| {
                    simple_commands(tokens, &self.tables.names.keywords)
                        .iter()
                        .find_map(|words| self.words(words, false))
                })
        })
    }

    /// One simple command. `guessed` says that a command could start here, as after a wrapper, so
    /// the first word may be an argument.
    fn words(&self, words: &[Word], guessed: bool) -> Option<Why> {
        self.deeper(|| {
            let start = words
                .iter()
                .position(|word| !ASSIGNMENT.is_match(&word.text))?;
            let (head, rest) = words[start..].split_first()?;
            let name = last(&head.text);
            if self.is_unreadable(head, name, rest) {
                return Some(&*self.tables.why.unreadable);
            }
            if let Some(why) = self.launched(name, rest) {
                return why;
            }
            let texts = texts(rest);
            if self.tables.names.shells.contains(name) {
                return self.shell(&texts);
            }
            if self.tables.names.sources.contains(&head.text) {
                return self.script(&texts);
            }
            if name == "eval" {
                return self.line(&texts.join(" "));
            }
            self.code(name, &texts)
                .or_else(|| (name == "find").then(|| self.find(rest)).flatten())
                .or_else(|| self.system(name, &texts))
                .or_else(|| self.files(name, rest, &texts))
                .or_else(|| self.off_the_pc(name, &texts))
                .or_else(|| self.jarvis(&head.text, &texts, guessed))
        })
    }

    /// Whether the shell would change the command word, or an argument that decides.
    fn is_unreadable(&self, head: &Word, name: &str, rest: &[Word]) -> bool {
        let names = &self.tables.names;
        if is_changed(head) {
            return true;
        }
        if name == "git" {
            return self.is_git_unreadable(rest);
        }
        if self.reads_a_verb(name) {
            // Up to its verb or script, the first word that is no option.
            for word in rest {
                if word.expanded || !word.text.starts_with('-') {
                    return word.expanded;
                }
            }
            return false;
        }
        let decide = [&names.wrappers, &names.buses, &names.by_arguments];
        decide.iter().any(|set| set.contains(name)) && rest.iter().any(|word| word.expanded)
    }

    fn reads_a_verb(&self, name: &str) -> bool {
        let names = &self.tables.names;
        [
            &names.shells,
            &names.interpreters,
            &names.awks,
            &names.publishers,
            &names.pushers,
        ]
        .iter()
        .any(|set| set.contains(name))
    }

    /// The command that a wrapper or a package runner starts. None when `name` is neither.
    fn launched(&self, name: &str, rest: &[Word]) -> Option<Option<Why>> {
        let names = &self.tables.names;
        if names.wrappers.contains(name) {
            return Some(self.wrapped(name, rest));
        }
        if names.starts_commands.contains(name) {
            return Some(self.runner(rest).0);
        }
        if interpreter(name) == "python" {
            return self.python_module(rest);
        }
        if name == "mise" {
            return self.mise(rest).map(Some);
        }
        let verbs = self.tables.run_verbs.get(name)?;
        let why = self.after_runs(name, rest, verbs)?;
        // The others are left to the checks of their own names when what they start is harmless.
        (why.is_some() || names.strict_runners.contains(name)).then_some(why)
    }

    /// The command is somewhere among the wrapper's words: each is judged as where it could start.
    fn wrapped(&self, name: &str, rest: &[Word]) -> Option<Why> {
        for (at, word) in rest.iter().enumerate() {
            let line = is_line(&word.text).then(|| self.line(&word.text)).flatten();
            if let Some(why) = line.or_else(|| self.words(&rest[at..], true)) {
                return Some(why);
            }
        }
        let names = &self.tables.names;
        let decides = |word: &Word| {
            let name = last(&word.text);
            name != "xargs"
                && (name == "git"
                    || self.reads_a_verb(name)
                    || [&names.wrappers, &names.buses, &names.by_arguments]
                        .iter()
                        .any(|set| set.contains(name)))
        };
        (name == "xargs" && rest.iter().any(decides)).then_some(&*self.tables.why.xargs)
    }

    /// `python -m uv run …`, or another runner. None when it is no such thing.
    fn python_module(&self, rest: &[Word]) -> Option<Option<Why>> {
        let options = self.tables.options.get("python")?;
        let mut ended = false;
        let mut words = rest.iter().enumerate();
        while let Some((at, word)) = words.next() {
            let does = if word.expanded {
                Does::Nothing
            } else {
                option(&word.text, options)
            };
            let Does::Runs(attached) = does else {
                if does == Does::TakesNext {
                    words.next();
                }
                ended |= !word.text.starts_with('-') || word.text == "-" || does == Does::HandsCode;
                continue;
            };
            let args = &rest[at + 1..];
            let (module, args) = if !attached.is_empty() {
                (attached, args)
            } else if let Some((module, args)) = args.split_first() {
                (&*module.text, args)
            } else {
                ("", args)
            };
            let why = if self.tables.names.jarvis.contains(module) {
                Some(self.own(&texts(args)))
            } else if self.tables.names.python_runners.contains(module) {
                self.launched(module, args)
            } else {
                None
            };
            if let Some(why) = why {
                return (why.is_some() || !ended).then_some(why);
            }
            if attached.is_empty() {
                return None; // what follows is the module's own
            }
        }
        None
    }

    /// `mise exec`: the command follows the first `--`, or is the text of `-c`. Without either, any
    /// word that is no option and no `tool@version` could start it.
    fn mise(&self, rest: &[Word]) -> Option<Why> {
        let at = rest
            .iter()
            .position(|word| matches!(&*word.text, "exec" | "x"));
        let Some(at) = at.filter(|at| !rest[..*at].iter().any(is_changed)) else {
            return self
                .is_changed_to_subcommand(rest)
                .then_some(&*self.tables.why.unreadable);
        };
        let words = &rest[at + 1..];
        for (at, word) in words.iter().enumerate() {
            let line = match words.get(at + 1) {
                Some(next) if matches!(&*word.text, "-c" | "--command") => Some(&*next.text),
                _ => word.text.strip_prefix("--command="),
            };
            if let Some(why) = line.and_then(|line| self.line(line)) {
                return Some(why);
            }
        }
        if let Some(dashes) = words.iter().position(|word| word.text == "--") {
            return self.words(&words[dashes + 1..], true);
        }
        let starts = |word: &Word| !word.text.starts_with('-') && !word.text.contains('@');
        (0..words.len())
            .filter(|at| starts(&words[*at]))
            .find_map(|at| self.words(&words[at..], true))
    }

    /// The command after a tool's `run`. None without one.
    fn after_runs(&self, name: &str, rest: &[Word], verbs: &Set) -> Option<Option<Why>> {
        let runs: Vec<usize> = (0..rest.len())
            .filter(|at| verbs.contains(&rest[*at].text) && !rest[*at].expanded)
            .collect();
        // A word that the shell changes could be `run`.
        let hidden = if self.tables.names.strict_runners.contains(name) || !runs.is_empty() {
            let first = runs.first().copied().unwrap_or(rest.len());
            rest[..first].iter().any(is_changed)
        } else {
            self.is_changed_to_subcommand(rest)
        };
        if hidden {
            return Some(Some(&self.tables.why.unreadable));
        }
        if runs.is_empty() {
            return None;
        }
        // An option's value may be spelled `run`, so a later one is tried too, while it stands where
        // the reading from the one before found no command yet.
        let mut reach = rest.len();
        for at in runs {
            if at > reach {
                break;
            }
            let after = &rest[at + 1..];
            let (why, start) = if name == "hatch" {
                self.runner(&without_environment(after))
            } else {
                self.runner(after)
            };
            if why.is_some() {
                return Some(why);
            }
            let found = at + 1 + start;
            // `tool` there is uv's own subcommand, whose `run` comes later.
            if rest.get(found).is_none_or(|word| word.text != "tool") {
                reach = found;
            }
        }
        Some(None)
    }

    /// Whether the shell changes a word up to a tool's subcommand. A word right after an option
    /// without `=` may be its value.
    fn is_changed_to_subcommand(&self, rest: &[Word]) -> bool {
        let mut after_option = false;
        for word in rest {
            if is_changed(word) {
                return true;
            }
            if word.text.starts_with('-') {
                after_option = self.may_have_value(&word.text);
            } else if after_option {
                after_option = false;
            } else {
                return false;
            }
        }
        false
    }

    fn may_have_value(&self, option: &str) -> bool {
        !option.contains('=') && !self.tables.names.runner_flags.contains(option)
    }

    /// The command that a package runner starts, among the words after its `run`: why it is serious,
    /// and where it starts. A word right after an option may be its value or already the command, so
    /// it is judged as both.
    fn runner(&self, rest: &[Word]) -> (Option<Why>, usize) {
        let mut after_option = false;
        for (at, word) in rest.iter().enumerate() {
            let text = &*word.text;
            if text == "--" {
                return (self.words(&rest[at + 1..], true), at + 1);
            }
            if text.starts_with('-') && !word.expanded {
                let value = text.split_once('=').map_or("", |(_, value)| value);
                if let Some(why) = is_line(value).then(|| self.line(value)).flatten() {
                    return (Some(why), at);
                }
                after_option = self.may_have_value(text);
                continue;
            }
            let line = (after_option && is_line(text))
                .then(|| self.line(text))
                .flatten();
            let why = line.or_else(|| self.words(&rest[at..], true));
            if why.is_some() || !after_option {
                return (why, at);
            }
            after_option = false;
        }
        (None, rest.len())
    }

    /// A shell: a command it is handed, its script, or commands it reads from input.
    fn shell(&self, texts: &[&str]) -> Option<Why> {
        let why = &self.tables.why;
        let (letters, start) = self.shell_options(texts);
        let mut lines = self.shell_lines(texts); // by where they stand, so none is judged twice
        let handed = letters.contains('c');
        if handed {
            lines.insert(start, texts.get(start).copied());
        }
        let line = lines
            .into_values()
            .find_map(|line| line.map_or(Some(&*why.unreadable), |line| self.line(line)));
        // After zsh's `-opipefail` the next word is the script after all.
        let found = line.or_else(|| (0..start).find_map(|at| self.script(&texts[at..])));
        if found.is_some() || handed {
            return found;
        }
        if letters.contains('s') || start >= texts.len() {
            return Some(&why.shell_input);
        }
        self.script(&texts[start..])
    }

    /// The letters of a shell's own options, and where the first word after them stands: the
    /// command after a `-c` (`-ceuo pipefail '…'`), else the script. Each `o` or `O` among joined
    /// letters takes a word of its own (`-euo pipefail`); a lone `-` reads input. A value that looks
    /// like options is read as both, for zsh takes one attached (`-opipefail -s`).
    fn shell_options(&self, texts: &[&str]) -> (String, usize) {
        let mut letters = String::new();
        let mut values = 0;
        let mut named = false;
        for (at, word) in texts.iter().enumerate() {
            if std::mem::take(&mut named) {
                continue; // the file of `--rcfile`, whatever its name looks like
            }
            let own = shell_letters(word);
            if values > 0 {
                values -= 1;
            } else if matches!(*word, "-" | "--") {
                if *word == "-" {
                    letters.push('s');
                }
                return (letters, at + 1);
            } else if word.starts_with(['-', '+']) {
                values = own.matches(['o', 'O']).count();
                named = self.tables.names.shell_valued.contains(*word);
            } else {
                return (letters, at);
            }
            letters.push_str(own); // after a `+` as well: bash runs the command of `+c` too
        }
        (letters, texts.len())
    }

    /// The command after each `-c`, wherever it stands: fish runs every one it is given.
    fn shell_lines<'a>(&self, texts: &[&'a str]) -> BTreeMap<usize, Option<&'a str>> {
        let mut lines = BTreeMap::new();
        for (at, word) in texts.iter().enumerate() {
            let (flag, value) = word.split_once('=').unwrap_or((word, ""));
            let after = texts.get(at + 1).copied();
            if shell_letters(word).contains('c') {
                lines.insert(at + 1, after);
            } else if self.tables.names.shell_code.contains(flag) {
                if !value.is_empty() {
                    lines.insert(at, Some(value));
                } else if after.is_some_and(|after| !after.is_empty()) {
                    lines.insert(at + 1, after);
                }
            }
        }
        lines
    }

    /// A script file and its own arguments: Jarvis's command may be one.
    fn script(&self, texts: &[&str]) -> Option<Why> {
        let (file, args) = texts.split_first()?;
        let own = self.tables.names.jarvis.contains(last(file));
        own.then(|| self.own(args)).flatten()
    }

    /// An interpreter that is handed code, as text or from input.
    fn code(&self, name: &str, texts: &[&str]) -> Option<Why> {
        let (names, why) = (&self.tables.names, &self.tables.why);
        if names.awks.contains(name) {
            let program = texts.iter().find(|word| !word.starts_with('-'));
            let runs = program.is_some_and(|text| text.contains("system") || text.contains('|'));
            return (runs && !texts.contains(&"-f")).then_some(&*why.awk);
        }
        let name = interpreter(name);
        let options = self.tables.options.get(&name)?;
        // An address is read without its line breaks and tabs.
        let is_code = |word: &&str| CODE_ADDRESS.is_match(&word.replace(['\t', '\r', '\n'], ""));
        let handed = names.runs_addresses.contains(&name) && texts.iter().any(is_code);
        if handed || any(&options.code, texts) {
            return Some(&why.code);
        }
        let mut words = texts.iter();
        while let Some(word) = words.next() {
            if *word == "-" {
                break;
            }
            if !word.starts_with('-') {
                return None; // a script or a subcommand
            }
            match option(word, options) {
                Does::HandsCode => return Some(&why.code),
                Does::Runs("") => return None,
                Does::TakesNext => _ = words.next(),
                Does::Runs(_) | Does::Nothing => {}
            }
        }
        (!any(&names.asks_about, texts)).then_some(&*why.code_input)
    }

    /// Every command that `find` runs on what it finds.
    fn find(&self, rest: &[Word]) -> Option<Why> {
        (0..rest.len())
            .filter(|at| self.tables.names.find_runs.contains(&rest[*at].text))
            .find_map(|at| {
                let run = &rest[at + 1..];
                let end = run.iter().position(|word| matches!(&*word.text, ";" | "+"));
                self.words(&run[..end.unwrap_or(run.len())], false)
            })
    }

    /// The system itself: rights, power, sessions, disks, other programs.
    fn system(&self, name: &str, rest: &[&str]) -> Option<Why> {
        let (names, why) = (&self.tables.names, &self.tables.why);
        let ends_session = |word: &&str| {
            ["terminate", "kill", "lock"]
                .iter()
                .any(|verb| word.starts_with(verb))
        };
        let checks: [(bool, &'static String); 6] = [
            (names.rights.contains(name), &why.rights),
            (self.is_power(name, rest), &why.power),
            (
                (name == "loginctl" && rest.iter().any(ends_session))
                    || (name == "uwsm" && rest.contains(&"stop")),
                &why.session,
            ),
            (
                name.starts_with("mkfs") || names.disks.contains(name),
                &why.disks,
            ),
            (
                names.ends.contains(name) || self.is_end(name, rest),
                &why.ends,
            ),
            (OMARCHY.is_match(name), &why.system),
        ];
        checks
            .iter()
            .find(|(found, _)| *found)
            .map(|(_, why)| &***why)
    }

    fn is_end(&self, name: &str, rest: &[&str]) -> bool {
        match name {
            "systemctl" => rest.contains(&"kill"),
            "fuser" => rest
                .iter()
                .any(|word| word.starts_with('-') && word.contains('k')),
            "hyprctl" => rest.contains(&"dispatch") && any(&self.tables.names.hyprland_ends, rest),
            _ => false,
        }
    }

    fn is_power(&self, name: &str, rest: &[&str]) -> bool {
        let names = &self.tables.names;
        names.power.contains(name)
            || (matches!(name, "systemctl" | "loginctl") && any(&names.power_verbs, rest))
            || (name == "systemctl" && rest.iter().any(|word| POWERS.is_match(word)))
            || (names.buses.contains(name)
                && rest.iter().any(|word| {
                    POWERS.is_match(word.rsplit_once('.').map_or(word, |(_, end)| end))
                }))
            || (name == "hyprctl" && rest.contains(&"exit"))
    }

    /// Files deleted or changed widely, and git work thrown away.
    fn files(&self, name: &str, rest: &[Word], texts: &[&str]) -> Option<Why> {
        let why = &self.tables.why;
        // `*`, `./*`, `src/.*`
        let everything =
            |word: &Word| word.globbed && matches!(last(&word.text), "*" | ".*" | "*.*");
        match name {
            "rm" if is_recursive(texts) || rest.iter().any(everything) => Some(&why.folders),
            "find" if texts.contains(&"-delete") => Some(&why.found),
            "find" if any(&self.tables.names.find_writes, texts) => Some(&why.overwrites),
            "chmod" | "chown" if is_recursive(texts) => Some(&why.permissions),
            "git" => self.git(texts),
            _ => None,
        }
    }

    fn off_the_pc(&self, name: &str, rest: &[&str]) -> Option<Why> {
        let (names, why) = (&self.tables.names, &self.tables.why);
        if name == "gh" {
            return Some(&why.github);
        }
        let publishes = (names.publishers.contains(name) && any(&names.publish_verbs, rest))
            || (names.pushers.contains(name) && any(&names.push_verbs, rest));
        publishes.then_some(&*why.package)
    }

    /// Where git's verb is, after git's own options.
    fn git_verb<'a>(&self, texts: impl Iterator<Item = &'a str>) -> usize {
        let (mut at, mut skip) = (0, false);
        for text in texts {
            if !std::mem::take(&mut skip) {
                if !text.starts_with('-') {
                    break;
                }
                skip = self.tables.names.git_valued.contains(text);
            }
            at += 1;
        }
        at + usize::from(skip)
    }

    /// Git that pushes, throws work away or sets its own configuration.
    fn git(&self, rest: &[&str]) -> Option<Why> {
        let why = &self.tables.why;
        let at = self.git_verb(rest.iter().copied());
        let (verb, after) = rest.get(at..)?.split_first()?;
        match *verb {
            "push" => Some(&why.push),
            "clean" => Some(&why.lost),
            "reset" if after.contains(&"--hard") => Some(&why.lost),
            "checkout" | "restore" | "switch" if has(after, &[".", "-f", "--force"]) => {
                Some(&why.lost)
            }
            "stash" if has(after, &["drop", "clear"]) => Some(&why.lost),
            "branch" if deletes_unmerged(after) => Some(&why.branch),
            "config" if !any(&self.tables.names.git_config_reads, after) => Some(&why.git_config),
            "init" | "clone"
                if after.iter().any(|word| {
                    ["--template", "-c", "--config"]
                        .iter()
                        .any(|some| word.starts_with(some))
                }) =>
            {
                Some(&why.git_config)
            }
            _ => None,
        }
    }

    /// Whether an expanded word stands where it could change what git does.
    fn is_git_unreadable(&self, rest: &[Word]) -> bool {
        let at = self.git_verb(rest.iter().map(|word| &*word.text));
        let expanded = |words: &[Word]| words.iter().any(|word| word.expanded);
        match rest.get(at) {
            None => expanded(rest),
            Some(verb) => {
                expanded(&rest[..=at])
                    || (self.tables.names.git_by_arguments.contains(&verb.text)
                        && expanded(&rest[at + 1..]))
            }
        }
    }

    /// Jarvis's own command for more than a report: it would act as the user, with no request behind
    /// it.
    fn jarvis(&self, head: &str, rest: &[&str], guessed: bool) -> Option<Why> {
        let names = &self.tables.names;
        let name = last(head);
        if names.jarvis_door.contains(name) {
            return match rest {
                ["command", _, rest @ ..] => self.own(rest),
                _ => None,
            };
        }
        let rest = if names.jarvis_starters.contains(&interpreter(name)) {
            let at = (0..rest.len()).find(|at| self.is_jarvis(rest[*at], &rest[at + 1..]))?;
            &rest[at + 1..]
        } else if self.names_jarvis(head) && (!guessed || self.is_jarvis(head, rest)) {
            rest
        } else {
            return None;
        };
        self.own(rest)
    }

    /// The same with the words after it.
    fn own(&self, rest: &[&str]) -> Option<Why> {
        let (names, why) = (&self.tables.names, &self.tables.why);
        if rest.iter().any(|word| is_request(word)) {
            return Some(&why.request);
        }
        let verb = rest.iter().find(|word| !word.starts_with('-'))?;
        let reports = verb.is_empty() || names.jarvis_reports.contains(*verb);
        (!reports).then_some(&*why.jarvis)
    }

    /// Whether a word names Jarvis's command, or a file that Python can run in its place.
    fn names_jarvis(&self, word: &str) -> bool {
        let (names, parts) = (&self.tables.names, parts(word));
        let ends = |file: &String| parts.ends_with(&file.split('/').collect::<Vec<_>>());
        names.jarvis.contains(last(word)) || names.jarvis_files.iter().any(ends)
    }

    /// Whether a word that may be an argument is Jarvis's command, given the words after it. A file
    /// of that name outside a `bin` folder is one only when a command of Jarvis's follows.
    fn is_jarvis(&self, word: &str, after: &[&str]) -> bool {
        let names = &self.tables.names;
        if !self.names_jarvis(word) {
            return false;
        }
        let named = names.jarvis.contains(last(word));
        let parts = parts(word);
        let folder = parts.iter().rev().nth(1).copied().unwrap_or("/");
        if named && (folder == "bin" || folder.starts_with('/')) {
            return true;
        }
        let verb = after.iter().find(|word| **word != "--" && !is_agent(word));
        verb.is_some_and(|verb| {
            names.jarvis_commands.contains(*verb)
                || names.jarvis_client_commands.contains(*verb)
                || is_request(verb)
        })
    }
}

/// What an interpreter's option does. Letters may be joined (`-Pc`, `-we`, `-0777ne`), up to the
/// first with a value.
fn option<'a>(word: &'a str, options: &Options) -> Does<'a> {
    let does = |flag: &str, value: Option<&'a str>| {
        if options.code.contains(flag) {
            Some(Does::HandsCode)
        } else if options.runs.contains(flag) {
            Some(Does::Runs(value.unwrap_or_default()))
        } else if options.valued.contains(flag) {
            Some(value.map_or(Does::TakesNext, |_| Does::Nothing))
        } else {
            None
        }
    };
    if word.starts_with("--") {
        let (flag, value) = match word.split_once('=') {
            Some((flag, value)) => (flag, Some(value)),
            None => (word, None),
        };
        return does(flag, value).unwrap_or(Does::Nothing);
    }
    let letters = word.strip_prefix('-').unwrap_or_default();
    let mut all = letters.char_indices();
    while let Some((at, letter)) = all.next() {
        let flag = format!("-{letter}");
        let value = &letters[at + letter.len_utf8()..];
        if let Some(does) = does(&flag, (!value.is_empty()).then_some(value)) {
            return does;
        }
        if options.letter.contains(&flag) {
            all.next();
            continue;
        }
        if options.joined.contains(&flag) || !letter.is_ascii_alphanumeric() {
            break;
        }
    }
    Does::Nothing
}

/// The letters of a shell's joined options (`-c`, `-lc`, `-euo`, `+x`).
fn shell_letters(word: &str) -> &str {
    word.strip_prefix(['-', '+'])
        .filter(|letters| letters.chars().all(|letter| letter.is_ascii_alphabetic()))
        .unwrap_or_default()
}

/// Takes off what `hatch run` has before its command: `+py=3.14` and `test:`.
fn without_environment(words: &[Word]) -> Vec<Word> {
    let mut words = words;
    loop {
        let Some(at) = words.iter().position(|word| !word.text.starts_with('-')) else {
            return words.to_vec();
        };
        if words[at].text.starts_with('+') {
            words = &words[at + 1..];
            continue;
        }
        let mut bare = words.to_vec();
        if let Some((name, command)) = bare[at].text.split_once(':')
            && !name.is_empty()
            && !name.contains(|char: char| char == '/' || is_space(char))
            && !command.is_empty()
            && !command.starts_with('\n')
        {
            bare[at].text = command.to_owned();
        }
        return bare;
    }
}

/// What Python's `\s` matches.
fn is_space(char: char) -> bool {
    char.is_whitespace() || ('\x1c'..='\x1f').contains(&char)
}

/// `-p` or `--print`, with its text or not, or short for it.
fn is_request(word: &str) -> bool {
    let name = word.split('=').next().unwrap_or_default();
    word.starts_with("-p") || (name.len() >= 3 && "--print".starts_with(name))
}

/// Jarvis's `--agent` flag, or short for it.
fn is_agent(word: &str) -> bool {
    word.len() >= 3 && "--agent-format".starts_with(word)
}

/// `-D`, or `-d` with `-f`: gone whatever the branch holds.
fn deletes_unmerged(after: &[&str]) -> bool {
    let short = |letter: char| {
        after.iter().any(|word| {
            word.starts_with('-') && !word.starts_with("--") && word[1..].contains(letter)
        })
    };
    let deletes = short('d') || after.contains(&"--delete");
    let forced = short('f') || after.contains(&"--force");
    short('D') || (deletes && forced)
}

fn is_recursive(rest: &[&str]) -> bool {
    rest.iter().any(|word| {
        *word == "--recursive"
            || (word.starts_with('-') && !word.starts_with("--") && word.contains(['r', 'R']))
    })
}
