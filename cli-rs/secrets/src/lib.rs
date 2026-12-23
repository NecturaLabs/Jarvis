//! What looks like a secret, and commands that would carry a password (`contracts/masks.json`).
//!
//! `packages/jarvis/src/jarvis/redact.py` holds the same rule for the Python programs, and
//! `contracts/cases/masks.json` holds both to the same answers.
#![forbid(unsafe_code)]
mod shapes;
pub use shapes::{Held, held};

use regex::{Captures, Regex};
use serde_json::Value;
use std::{borrow::Cow, sync::LazyLock};

pub mod typed;

pub const MARK: &str = "[redacted]";

struct Secrets {
    key_block: Regex,
    url_login: Regex,
    named: Regex,
    named_in_path: Regex,
    bearer: Regex,
    token: Regex,
    key_id: Regex,
    jwt: Regex,
    token_or_word: Regex,
    token_run: usize,
    long_token_run: usize,
    key_begins: Regex,
    word_ends: Regex,
    no_secret: Regex,
    field: Regex,
}

/// How `sudo` is told to read a password from its input.
struct PasswordInput {
    sudo: Regex,
    option: Regex,
    short_with_value: String,
    long_with_value: Vec<String>,
    longest: usize,
}

// The tests of this crate read the whole file, so one that is wrong does not get far.
fn contract(part: &str) -> Value {
    let mut masks: Value = serde_json::from_str(jarvis_contracts::MASKS).unwrap();
    masks[part].take()
}

/// A shared pattern with its white space filled in. It knows the case of plain letters only, as in
/// Python: no `ı` for an `i`, and no Kelvin sign for a `k`.
fn pattern(text: &str) -> Regex {
    let mut text = text.replace("(?i:", "(?i-u:");
    for space in ["space", "line_space"] {
        let class = contract(space);
        text = text.replace(&format!("{{{space}}}"), class.as_str().unwrap());
    }
    Regex::new(&text).unwrap()
}

static SECRETS: LazyLock<Secrets> = LazyLock::new(|| {
    let part = contract("secrets");
    let text = |name: &str| part[name].as_str().unwrap();
    let named = |value: &str| pattern(&format!("{}(?P<value>{value})", text("named")));
    Secrets {
        key_block: pattern(text("key_block")),
        url_login: pattern(text("url_login")),
        named: named(text("value")),
        named_in_path: named(text("value_in_path")),
        bearer: pattern(text("bearer")),
        token: pattern(text("token")),
        key_id: pattern(text("key_id")),
        jwt: pattern(text("jwt")),
        token_or_word: pattern(text("token_or_word")),
        token_run: part["token_run"].as_u64().unwrap() as usize,
        long_token_run: part["long_token_run"].as_u64().unwrap() as usize,
        key_begins: pattern(&format!(r"\A(?:{})", text("key_begins"))),
        word_ends: pattern(text("word_ends")),
        no_secret: pattern(&format!(r"\A{}", text("no_secret"))),
        field: pattern(text("field")),
    }
});
static INPUT: LazyLock<PasswordInput> = LazyLock::new(|| {
    let part = contract("password_input");
    let text = |name: &str| part[name].as_str().unwrap();
    PasswordInput {
        sudo: pattern(text("sudo")),
        option: pattern(text("option")),
        short_with_value: text("short_with_value").to_owned(),
        long_with_value: serde_json::from_value(part["long_with_value"].clone()).unwrap(),
        longest: part["longest"].as_u64().unwrap() as usize,
    }
});
static UNSEEN: LazyLock<Regex> = LazyLock::new(|| pattern(contract("unseen").as_str().unwrap()));
static NAMED_CUT: LazyLock<Regex> =
    LazyLock::new(|| pattern(contract("named_cut").as_str().unwrap()));
/// How much before a key is looked at for a colour or an escape.
const NEAR_BYTES: usize = 32;
static ENV_ASSIGN: LazyLock<Regex> = LazyLock::new(|| pattern(r"^[A-Za-z_][A-Za-z_0-9]*="));

/// Whether a key goes on from one of `letters`, so that it can be a part of a word. No word goes on
/// after a terminal's colour or an escape such as `\n`, whose last letter is none of a word's.
fn follows(text: &str, start: usize, letters: fn(&u8) -> bool) -> bool {
    let near = text.floor_char_boundary(start.saturating_sub(NEAR_BYTES));
    text.as_bytes()[..start].last().is_some_and(letters)
        && !SECRETS.word_ends.is_match(&text[near..start])
}

/// Whether a match is the end of an ordinary word, as in "risk-assessment", and no token.
///
/// One that follows `_`, `-` or a digit needs only a digit in it to count, so that "en-sk-model-name"
/// stays. One that follows a letter counts only with a run in it that no word has:
/// small letters, capitals and digits together, or a very long one of digits and one of the others.
fn is_word(text: &str, start: usize, found: &str) -> bool {
    let no_word = |run: &str| {
        let holds = |kind: fn(&u8) -> bool| run.as_bytes().iter().any(kind);
        let (small, capital) = (holds(u8::is_ascii_lowercase), holds(u8::is_ascii_uppercase));
        run.len() >= SECRETS.token_run
            && holds(u8::is_ascii_digit)
            && ((small && capital) || ((small || capital) && run.len() >= SECRETS.long_token_run))
    };
    if !follows(text, start, u8::is_ascii_alphabetic) {
        return !found.bytes().any(|c| c.is_ascii_digit()) && follows(text, start, glued);
    }
    !found
        .split(|c: char| !c.is_ascii_alphanumeric())
        .any(no_word)
}

fn glued(c: &u8) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-')
}

/// Whether a match is a key's ID, and not a part of a word such as "southeastasia…". No word has a
/// digit in it. Without one, only capitals that do not go on from another count.
fn is_key_id(text: &str, start: usize, found: &str) -> bool {
    found.bytes().any(|c| c.is_ascii_digit())
        || (found.starts_with('A') && !follows(text, start, u8::is_ascii_uppercase))
}

/// The mark between the parts of a match that stay.
fn marked(found: &Captures<'_>) -> String {
    let part = |name| found.name(name).map_or("", |part| part.as_str());
    [part("before"), MARK, part("after")].concat()
}

fn replaced<'t>(
    text: Cow<'t, str>,
    pattern: &Regex,
    with: impl Fn(&Captures<'_>) -> String,
) -> Cow<'t, str> {
    match pattern.replace_all(&text, with) {
        Cow::Owned(new) => new.into(),
        Cow::Borrowed(_) => text,
    }
}

fn mask(text: &str, named: &Regex) -> String {
    if credential_input(text) {
        return MARK.to_owned();
    }
    let secrets = &*SECRETS;
    let text = replaced(text.into(), &secrets.key_block, marked);
    let text = replaced(text, &secrets.url_login, marked);
    let text = replaced(text, &secrets.bearer, marked);
    let text = replaced(text, &secrets.token, marked);
    let whole = text.clone();
    let text = replaced(text, &secrets.key_id, |found| match found.get(0) {
        Some(word) if !is_key_id(&whole, word.start(), word.as_str()) => word.as_str().to_owned(),
        _ => MARK.to_owned(),
    });
    let text = replaced(text, &secrets.jwt, |found| match found.name("signed") {
        Some(_) => MARK.to_owned(),
        None => found[0].to_owned(),
    });
    let whole = text.clone();
    let text = replaced(text, &secrets.token_or_word, |found| match found.get(0) {
        Some(word) if is_word(&whole, word.start(), word.as_str()) => word.as_str().to_owned(),
        _ => MARK.to_owned(),
    });
    replaced(text, named, |found| {
        if secrets.no_secret.is_match(&found["value"]) {
            found[0].to_owned()
        } else {
            marked(found)
        }
    })
    .into_owned()
}

/// `text` with every secret in it masked that has the shape of one.
pub fn masked(text: &str) -> String {
    mask(text, &SECRETS.named)
}

/// `text` without what a reader does not see: control and format characters, and a terminal's
/// sequences whole, such as a colour. Line breaks and tabs stay, and so do the joiners within an emoji
/// or a word. Taken out before `masked`, since one of them in the middle of a key hides it from the
/// patterns and not from the reader. Where one stood between a word and a key, a space takes its
/// place: the key would look like the end of that word.
pub fn visible(text: &str) -> Cow<'_, str> {
    let text = NAMED_CUT.replace_all(text, "${before}${after}");
    let mut clean = String::new();
    let (mut ends, mut from) = (Vec::new(), 0);
    for unseen in UNSEEN.find_iter(&text) {
        clean.push_str(&text[from..unseen.start()]);
        from = unseen.end();
        ends.push(clean.len());
    }
    if ends.is_empty() {
        return text;
    }
    clean.push_str(&text[from..]);
    ends.dedup();
    ends.retain(|&at| {
        clean.as_bytes()[..at].last().is_some_and(glued)
            && SECRETS.key_begins.is_match(&clean[at..])
    });
    let (mut shown, mut from) = (String::with_capacity(clean.len() + ends.len()), 0);
    for at in ends {
        shown.push_str(&clean[from..at]);
        shown.push(' ');
        from = at;
    }
    shown.push_str(&clean[from..]);
    shown.into()
}

/// A path with its secrets masked: what follows `password=` ends with the name of a folder or file.
pub fn masked_path(path: &str) -> String {
    mask(path, &SECRETS.named_in_path)
}

/// Whether the name of a tool or an argument is one, and nothing the model hid in its place: letters,
/// `_` and `-`, with at most one number of up to three digits.
pub fn is_plain_name(name: &str) -> bool {
    let is_letter = |c: char| c.is_ascii_alphabetic() || c == '_' || c == '-';
    let rest = name.trim_start_matches(is_letter);
    let after = rest.trim_start_matches(|c: char| c.is_ascii_digit());
    let digits = rest.len() - after.len();
    name.len() <= 60
        && rest.len() < name.len()
        && (rest.is_empty() || ((1..=3).contains(&digits) && after.chars().all(is_letter)))
}

/// Whether a field of this name holds a password or key. Its value alone may not look like one.
pub fn is_secret_field(name: &str) -> bool {
    SECRETS.field.is_match(&visible(name))
}

/// The same value with `mask` over every string in it, names included. What an object holds under
/// the name of a secret is masked whatever it is, but for null and yes or no.
pub fn masked_value(value: &Value, mask: &impl Fn(&str) -> String) -> Value {
    match value {
        Value::String(text) => mask(text).into(),
        Value::Array(rows) => rows.iter().map(|row| masked_value(row, mask)).collect(),
        Value::Object(fields) => fields
            .iter()
            .map(|(name, value)| {
                let is_plain = value.is_null() || value.is_boolean();
                let shown = if !is_plain && is_secret_field(name) {
                    MARK.into()
                } else {
                    masked_value(value, mask)
                };
                (mask(name), shown)
            })
            .collect::<serde_json::Map<_, _>>()
            .into(),
        other => other.clone(),
    }
}

fn sudo_option(word: &str) -> (bool, bool) {
    if word.starts_with("--") {
        let (name, has_eq) = match word.split_once('=') {
            Some((n, _)) => (n, true),
            None => (word, false),
        };
        return (
            name == "--stdin",
            INPUT.long_with_value.iter().any(|known| known == name) && !has_eq,
        );
    }
    let flags = &word.as_bytes()[1..];
    for (index, &flag) in flags.iter().enumerate() {
        if flag == b'S' {
            return (true, false);
        }
        if INPUT.short_with_value.as_bytes().contains(&flag) {
            return (false, index == flags.len() - 1);
        }
    }
    (false, false)
}

fn split_posix(input: &str) -> Option<Vec<String>> {
    let mut words = Vec::new();
    let mut buf = String::new();
    let mut started = false;
    let mut quote: Option<char> = None;
    for ch in input.chars() {
        if let Some(q) = quote {
            if ch == q {
                quote = None;
            } else {
                buf.push(ch);
            }
            continue;
        }
        if matches!(ch, '\'' | '"') {
            quote = Some(ch);
            started = true;
            continue;
        }
        // As `shlex` in Python splits them, and a shell.
        if matches!(ch, ' ' | '\t' | '\r' | '\n') {
            if started {
                words.push(std::mem::take(&mut buf));
                started = false;
            }
            continue;
        }
        started = true;
        buf.push(ch);
    }
    if quote.is_some() {
        return None;
    }
    if started {
        words.push(buf);
    }
    Some(words)
}

/// The words of a command, none when it ends inside quotes. Only the start of a very long one is
/// split, as in Python, where the rest would take seconds: the options of `sudo` come first. A quote
/// that is open where it is cut is closed there.
fn split_start(args: &str) -> Option<Vec<String>> {
    match args.char_indices().nth(INPUT.longest) {
        None => split_posix(args),
        Some((cut, _)) => ["", "'", "\""]
            .iter()
            .find_map(|end| split_posix(&format!("{}{end}", &args[..cut]))),
    }
}

fn sudo_stdin(args: &str) -> bool {
    if args
        .chars()
        .any(|c| matches!(c, '$' | '`' | '<' | '>' | '(' | ')' | '\\'))
    {
        return INPUT.option.is_match(args);
    }
    let Some(words) = split_start(args) else {
        return INPUT.option.is_match(args);
    };
    let mut iter = words.into_iter();
    while let Some(word) = iter.next() {
        if ENV_ASSIGN.is_match(&word) {
            continue;
        }
        if !word.starts_with('-') || matches!(word.as_str(), "-" | "--") {
            break;
        }
        let (reads_stdin, takes_value) = sudo_option(&word);
        if reads_stdin {
            return true;
        }
        if takes_value {
            let _ = iter.next();
        }
    }
    false
}

/// Detect commands requesting password input through standard input.
pub fn credential_input(text: &str) -> bool {
    INPUT
        .sudo
        .captures_iter(text)
        .any(|c| c.get(1).is_some_and(|m| sudo_stdin(m.as_str())))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// `tests/test_redact.py` holds the Python programs to the same file.
    #[test]
    fn secrets_are_masked_as_the_shared_cases_say() {
        let cases: Value =
            serde_json::from_str(include_str!("../../../contracts/cases/masks.json")).unwrap();
        let mut seen = 0;
        for case in cases["texts"].as_array().unwrap() {
            let text = case["text"].as_str().unwrap();
            let shown = case["shown"].as_str().unwrap_or(text);
            assert_eq!(masked(text), shown, "{text}");
            assert_eq!(masked(shown), shown, "masked twice: {text}");
            seen += 1;
        }
        for case in cases["paths"].as_array().unwrap() {
            assert_eq!(
                masked_path(case["path"].as_str().unwrap()),
                case["shown"],
                "{case}"
            );
            seen += 1;
        }
        for case in cases["visible"].as_array().unwrap() {
            let text = visible(case["text"].as_str().unwrap());
            assert_eq!(masked(&text), case["shown"], "{case}");
            seen += 1;
        }
        for case in cases["values"].as_array().unwrap() {
            assert_eq!(
                masked_value(&case["value"], &masked),
                case["shown"],
                "{case}"
            );
            seen += 1;
        }
        for case in cases["cleaned_values"].as_array().unwrap() {
            let shown = masked_value(&case["value"], &|text| masked(&visible(text)));
            assert_eq!(shown, case["shown"], "{case}");
            seen += 1;
        }
        for (holds, names) in cases["fields"].as_object().unwrap() {
            for name in names.as_array().unwrap() {
                let name = name.as_str().unwrap();
                assert_eq!(is_secret_field(name), holds == "yes", "{name}");
                seen += 1;
            }
        }
        for (is_one, names) in cases["plain_names"].as_object().unwrap() {
            for name in names.as_array().unwrap() {
                let name = name.as_str().unwrap();
                assert_eq!(is_plain_name(name), is_one == "yes", "{name}");
                seen += 1;
            }
        }
        for (reads, commands) in cases["password_input"].as_object().unwrap() {
            for command in commands.as_array().unwrap() {
                let command = command.as_str().unwrap();
                assert_eq!(credential_input(command), reads == "yes", "{command}");
                seen += 1;
            }
        }
        assert!(seen > 80, "{seen}");
    }
}
