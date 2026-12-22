//! What a page is shown of a reply that is kept: its steps, its todo list and its words. All of it
//! is masked once more as it is read, by the same patterns as in the Python server.

use std::fmt::Write as _;

use anyhow::Context as _;
use fancy_regex::{Captures, Regex};
use jarvis_contracts::{CHOICES, Json, LIMITS};
use serde::Deserialize;
use serde_json::{Map, Value, json};

use crate::words::strip;

const MARK: &str = "[redacted]";
/// A token this long or longer keeps its ends, so that one can tell which it was.
const KEEPS_ITS_ENDS: usize = 18;
/// What `cut` adds may stand past a limit in words that were cut before they were kept.
const ROOM_FOR_A_NOTE: usize = 64;

const TRACE: Json = LIMITS.at("trace");
const MOST_STEPS: usize = TRACE.at("calls").whole();
const LONGEST_TARGET: usize = TRACE.at("target_characters").whole();
const LONGEST_TOOL: usize = TRACE.at("tool_characters").whole();
const LONGEST_CALL: usize = TRACE.at("call_characters").whole();
const LONGEST_ARGUMENTS: usize = TRACE.at("arguments_characters").whole();
const LONGEST_SUMMARY: usize = TRACE.at("summary_characters").whole();
const LONGEST_OUTPUT: usize = TRACE.at("output_characters").whole();
const LONGEST_THOUGHT: usize = TRACE.at("thought_characters").whole();
const LONGEST_NOTE: usize = 100;
const MOST_SECONDS: f64 = TRACE.at("seconds").number();
const LONGEST_TRACE: usize = TRACE.at("saved_characters").whole();

const MOST_TODOS: usize = LIMITS.at("todo").at("items").whole();
const LONGEST_TODO: usize = LIMITS.at("todo").at("characters").whole();
const LONGEST_TODOS: usize = MOST_TODOS * (LONGEST_TODO * 2 + 64);

const LABELS: Json = CHOICES.at("step_label");
const OPERATIONS: [&str; 33] = LABELS.names();
const CATEGORIES: [&str; 18] = CHOICES.at("step_category").list();
const OUTCOMES: [&str; 5] = CHOICES.at("step_outcome").names();
const TODO_STATUS: [&str; 3] = CHOICES.at("todo_status").names();
const OTHER: [&str; 2] = ["other", "Using a tool"];

/// What the Python server tells of the words it masks and the notes it adds.
#[derive(Deserialize)]
pub struct Told {
    /// This machine's own paths, addresses and keys, longest first.
    private: Vec<String>,
    receipt_label: String,
    /// A sentence of a receipt, at the start of what is left of a line.
    receipt: String,
}

#[derive(Deserialize)]
struct Masks {
    secrets: Secrets,
    set_up: SetUp,
    control: String,
}

#[derive(Deserialize)]
struct Secrets {
    key_block: String,
    token: String,
    bearer: String,
    url_password: String,
}

#[derive(Deserialize)]
struct SetUp {
    home: String,
    mount: String,
    address: String,
}

pub struct Shown {
    key_block: Regex,
    token: Regex,
    bearer: Regex,
    url_password: Regex,
    private: Vec<String>,
    home: Regex,
    mount: Regex,
    address: Regex,
    control: Regex,
    file: Regex,
    host: Regex,
    receipt_label: String,
    receipt: Regex,
}

impl Shown {
    pub fn new(told: Told) -> anyhow::Result<Self> {
        let masks: Masks = serde_json::from_str(jarvis_contracts::MASKS)?;
        Ok(Self {
            key_block: as_python(&masks.secrets.key_block)?,
            token: as_python(&masks.secrets.token)?,
            bearer: as_python(&masks.secrets.bearer)?,
            url_password: as_python(&masks.secrets.url_password)?,
            private: told.private,
            home: as_python(&masks.set_up.home)?,
            mount: as_python(&masks.set_up.mount)?,
            address: as_python(&masks.set_up.address)?,
            control: as_python(&masks.control)?,
            file: as_python(r"\A[\w][\w .-]*\z")?,
            host: as_python(
                r"\A(?:[a-z0-9][a-z0-9.-]*\.[a-z][a-z0-9-]*|Search result #[1-9][0-9]{0,3})\z",
            )?,
            receipt_label: told.receipt_label,
            receipt: as_python(&format!(r"\A(?:{})", told.receipt))?,
        })
    }

    /// `text` with every secret in it masked that has the shape of one.
    pub fn without_secrets(&self, text: &str) -> anyhow::Result<String> {
        if jarvis_secrets::credential_input(text) {
            return Ok(MARK.to_owned());
        }
        let text = replace(&self.key_block, text, |_| format!("{MARK} private key"))?;
        let text = replace(&self.token, &text, |found| ends_of(&found[0]))?;
        let text = replace(&self.bearer, &text, |found| {
            format!("{}{}", &found[1], ends_of(&found[2]))
        })?;
        replace(&self.url_password, &text, |found| {
            format!("{}{MARK}{}", &found[1], &found[3])
        })
    }

    /// `text` without secrets, and without what tells how this service is set up.
    fn masked(&self, text: &str) -> anyhow::Result<String> {
        const PATH: &str = "[jarvis]";
        const ADDRESS: &str = "[internal address]";
        let mut text = self.without_secrets(text)?;
        for value in &self.private {
            if text.contains(value) {
                text = text.replace(
                    value,
                    if value.starts_with('/') {
                        PATH
                    } else {
                        ADDRESS
                    },
                );
            }
        }
        let text = replace(&self.home, &text, |_| "/home/[user]".to_owned())?;
        let text = replace(&self.mount, &text, |_| PATH.to_owned())?;
        replace(&self.address, &text, |_| ADDRESS.to_owned())
    }

    /// `text` masked, without control characters, and cut to `most` characters with a note.
    pub fn cut(&self, text: &str, most: usize) -> anyhow::Result<String> {
        let text = self.masked(text)?.replace("\r\n", "\n").replace('\r', "\n");
        let clean = replace(&self.control, &text, |_| String::new())?;
        let Some((end, _)) = clean.char_indices().nth(most) else {
            return Ok(clean);
        };
        let rest = grouped(clean[end..].chars().count());
        let kept = &clean[..end];
        Ok(format!("{kept}\n… {rest} more characters not shown"))
    }

    /// The words under `name`, masked, or "" when they are none or longer than they may be.
    fn bounded(&self, entry: &Value, name: &str, most: usize) -> anyhow::Result<String> {
        let clean = self.masked(entry[name].as_str().unwrap_or_default())?;
        let clean = replace(&self.control, &clean, |_| String::new())?;
        let fits = clean.chars().count() <= most + ROOM_FOR_A_NOTE;
        Ok(if fits { clean } else { String::new() })
    }

    /// The steps of a reply, from what is kept of them. What is damaged is left out.
    pub fn steps(&self, kept: &str) -> anyhow::Result<Vec<Value>> {
        if kept.chars().count() > LONGEST_TRACE {
            return Ok(Vec::new());
        }
        // What this program cannot read, Python may: then the request is handed on.
        let kept: Value = serde_json::from_str(kept)?;
        let mut rows = Vec::new();
        for entry in kept.as_array().into_iter().flatten().take(MOST_STEPS) {
            let (Some(status), Some(action)) = (entry["status"].as_str(), entry["action"].as_str())
            else {
                continue;
            };
            if !OUTCOMES.contains(&status) {
                continue;
            }
            let number = entry["step_id"].as_i64();
            let label = entry["label"].as_str();
            let row = match (action, label) {
                ("note", Some(label)) if number.is_some_and(|number| number < 0) => Some(json!({
                    "step_id": -1 - i64::try_from(rows.len())?,
                    "action": "note",
                    "label": self.cut(label, LONGEST_NOTE)?,
                    "status": "done",
                })),
                ("thought", _) => self.thought(entry)?,
                _ => self.call(entry, status, [action, label.unwrap_or_default()])?,
            };
            rows.extend(row);
        }
        Ok(rows)
    }

    fn thought(&self, entry: &Value) -> anyhow::Result<Option<Value>> {
        let text = self.bounded(entry, "text", LONGEST_THOUGHT)?;
        let Some(number) = step_number(entry).filter(|_| !text.is_empty()) else {
            return Ok(None);
        };
        let mut row = json!({
            "step_id": number,
            "action": "thought",
            "label": "Thinking",
            "status": "done",
            "text": text,
        });
        if let Some(seconds) = seconds(entry) {
            row["seconds"] = seconds.into();
        }
        Ok(Some(row))
    }

    fn call(&self, entry: &Value, status: &str, kind: [&str; 2]) -> anyhow::Result<Option<Value>> {
        let Some(number) = step_number(entry) else {
            return Ok(None);
        };
        // Only the classes this server knows are shown under their own words.
        let known = OPERATIONS.iter().any(|name| LABELS.at(name).list() == kind);
        let [action, label] = if known { kind } else { OTHER };
        let mut row = Map::new();
        row.insert("step_id".to_owned(), number.into());
        row.insert("action".to_owned(), action.into());
        row.insert("label".to_owned(), label.into());
        row.insert("status".to_owned(), status.into());
        let category = entry["category"].as_str();
        if let Some(category) = category.filter(|category| CATEGORIES.contains(category)) {
            row.insert("category".to_owned(), category.into());
        }
        if let Some(target) = entry["detail"].as_str()
            && self.is_target(action, target)?
        {
            row.insert("detail".to_owned(), target.into());
        }
        let mut add = |name: &str, most| -> anyhow::Result<()> {
            let words = self.bounded(entry, name, most)?;
            if !words.is_empty() {
                row.insert(name.to_owned(), words.into());
            }
            Ok(())
        };
        add("name", LONGEST_TOOL)?;
        add("call", LONGEST_CALL)?;
        add("input", LONGEST_ARGUMENTS)?;
        if status == "blocked" {
            add("summary", LONGEST_SUMMARY)?;
        }
        if let Some(seconds) = seconds(entry) {
            row.insert("seconds".to_owned(), seconds.into());
        }
        let mut add = |name: &str, most| -> anyhow::Result<()> {
            let words = self.bounded(entry, name, most)?;
            if !words.is_empty() && !row.contains_key(name) {
                row.insert(name.to_owned(), words.into());
            }
            Ok(())
        };
        add("summary", LONGEST_SUMMARY)?;
        add("output", LONGEST_OUTPUT)?;
        Ok(Some(row.into()))
    }

    /// Whether `words` name one file or one host, and nothing more.
    fn is_target(&self, action: &str, words: &str) -> anyhow::Result<bool> {
        let shape = match action {
            "folder" | "read" | "write" | "file_search" => &self.file,
            "page" | "open_page" => &self.host,
            _ => return Ok(false),
        };
        Ok(words.chars().count() <= LONGEST_TARGET
            && shape.is_match(words)?
            && !self.without_secrets(words)?.contains(MARK))
    }

    /// A kept todo list. One that is damaged or too long is empty.
    pub fn todos(&self, kept: &str) -> anyhow::Result<Vec<Value>> {
        if kept.chars().count() > LONGEST_TODOS {
            return Ok(Vec::new());
        }
        let kept: Value = serde_json::from_str(kept)?;
        let Some(items) = kept.as_array().filter(|items| items.len() <= MOST_TODOS) else {
            return Ok(Vec::new());
        };
        let mut rows = Vec::new();
        for item in items {
            let words = |name: &str| strip(item[name].as_str().unwrap_or_default());
            let (content, active) = (words("content"), words("activeForm"));
            let status = item["status"].as_str().unwrap_or_default();
            if content.is_empty() || !TODO_STATUS.contains(&status) {
                return Ok(Vec::new());
            }
            let mut row = json!({"content": self.cut(content, LONGEST_TODO)?, "status": status});
            if !active.is_empty() {
                row["activeForm"] = self.cut(active, LONGEST_TODO)?.into();
            }
            rows.push(row);
        }
        Ok(rows)
    }

    /// A reply without the receipts the model wrote itself. The server's own is the first line.
    pub fn reply(&self, reply: &str) -> anyhow::Result<String> {
        if !reply.contains(&self.receipt_label) {
            return Ok(reply.to_owned());
        }
        let mut cleaned = String::with_capacity(reply.len());
        let mut fence = "";
        for (at, line) in lines(reply).enumerate() {
            if let Some((marker, rest)) = fenced(line) {
                if fence.is_empty() {
                    fence = marker;
                } else if marker.starts_with(fence) && strip(rest).is_empty() {
                    fence = "";
                }
            } else if fence.is_empty() && at > 0 {
                cleaned.push_str(self.without_receipt(line)?);
                continue;
            }
            cleaned.push_str(line);
        }
        Ok(if cleaned == reply {
            cleaned
        } else {
            cleaned.trim_matches('\n').to_owned()
        })
    }

    fn without_receipt<'a>(&self, line: &'a str) -> anyhow::Result<&'a str> {
        let Some(mut rest) = line.strip_prefix(&self.receipt_label) else {
            return Ok(line);
        };
        let mut is_receipt = false;
        while let Some(sentence) = self.receipt.find(rest)? {
            is_receipt = true;
            rest = rest[sentence.end()..].trim_start_matches([' ', '\t']);
        }
        Ok(match (is_receipt, strip(rest)) {
            (false, _) => line,
            (true, "") => "",
            (true, _) => rest,
        })
    }
}

/// `pattern` with the words and the white space of Python, which are not quite those of Rust.
fn as_python(pattern: &str) -> anyhow::Result<Regex> {
    let mut rust = String::with_capacity(pattern.len());
    let mut in_class = false;
    let mut letters = pattern.chars();
    while let Some(letter) = letters.next() {
        let class = match letter {
            '\\' => match letters.next().context("a pattern ends with a backslash")? {
                'w' => r"\p{L}\p{N}_",
                's' => r"\s\x1c-\x1f",
                'b' if !in_class => {
                    let word = r"[\p{L}\p{N}_]";
                    write!(rust, "(?:(?<={word})(?!{word})|(?<!{word})(?={word}))")?;
                    continue;
                }
                other => {
                    rust.extend(['\\', other]);
                    continue;
                }
            },
            _ => {
                in_class = letter == '[' || (in_class && letter != ']');
                rust.push(letter);
                continue;
            }
        };
        let _ = if in_class {
            rust.write_str(class)
        } else {
            write!(rust, "[{class}]")
        };
    }
    Ok(Regex::new(&rust)?)
}

fn replace(
    pattern: &Regex,
    text: &str,
    with: impl Fn(&Captures<'_, str>) -> String,
) -> anyhow::Result<String> {
    Ok(pattern.try_replacen(text, 0, with)?.into_owned())
}

/// A masked token: the ends of a long one stay.
fn ends_of(token: &str) -> String {
    // Counted in letters: the patterns also take some that are longer than a byte.
    let letters = token.chars().count();
    if letters < KEEPS_ITS_ENDS {
        return MARK.to_owned();
    }
    let first: String = token.chars().take(6).collect();
    let last: String = token.chars().skip(letters - 4).collect();
    format!("{first}{MARK}{last}")
}

fn step_number(entry: &Value) -> Option<u64> {
    let number = entry["step_id"].as_u64()?;
    (1..=MOST_STEPS as u64).contains(&number).then_some(number)
}

/// How long a step took, to a tenth of a second.
fn seconds(entry: &Value) -> Option<f64> {
    let seconds = entry["seconds"].as_f64()?;
    let is_one = (0.0..=MOST_SECONDS).contains(&seconds);
    is_one.then(|| format!("{seconds:.1}").parse().ok())?
}

/// `number` with a comma after each three digits.
fn grouped(number: usize) -> String {
    let digits = number.to_string();
    let mut out = String::new();
    for (at, digit) in digits.chars().enumerate() {
        if at > 0 && (digits.len() - at).is_multiple_of(3) {
            out.push(',');
        }
        out.push(digit);
    }
    out
}

/// The lines of `text` as Python splits them, each with what ends it.
fn lines(text: &str) -> impl Iterator<Item = &str> {
    let ends = |letter| {
        matches!(
            letter,
            '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{1c}'
                ..='\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}'
        )
    };
    let mut rest = text;
    std::iter::from_fn(move || {
        if rest.is_empty() {
            return None;
        }
        let end = rest.find(ends).map_or(rest.len(), |at| {
            let letter = rest[at..].chars().next().map_or(0, char::len_utf8);
            at + if rest[at..].starts_with("\r\n") {
                2
            } else {
                letter
            }
        });
        let line;
        (line, rest) = rest.split_at(end);
        Some(line)
    })
}

/// The marks that open or close a block of code, and what follows them on the line.
fn fenced(line: &str) -> Option<(&str, &str)> {
    let line = line.strip_suffix('\n').unwrap_or(line);
    let marks = line.trim_start_matches(' ');
    let mark = marks
        .chars()
        .next()
        .filter(|mark| matches!(mark, '`' | '~'))?;
    let rest = marks.trim_start_matches(mark);
    let marker = &marks[..marks.len() - rest.len()];
    (line.len() - marks.len() <= 3 && marker.len() >= 3).then_some((marker, rest))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Inputs with what the Python server answers: `tests/test_webchat_shown.py` checks them there.
    #[test]
    fn what_is_kept_is_shown_as_the_python_server_shows_it() -> anyhow::Result<()> {
        let file = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../contracts/cases/shown.json"
        );
        let mut cases: Value = serde_json::from_slice(&std::fs::read(file)?)?;
        let shown = Shown::new(serde_json::from_value(cases["told"].take())?)?;
        for case in cases["cases"].as_array().context("no cases")? {
            let kept = case["kept"].as_str().context("no text")?;
            let said = match case["as"].as_str().context("no kind")? {
                "steps" => shown.steps(kept)?.into(),
                "todos" => shown.todos(kept)?.into(),
                "reply" => shown.reply(kept)?.into(),
                "cut" => Value::from(shown.cut(kept, 60)?),
                other => anyhow::bail!("unknown kind {other}"),
            };
            assert_eq!(said, case["shown"], "{case}");
        }
        Ok(())
    }
}
