//! Changes some keys of a file and leaves the rest of it as the user wrote it.

use serde_json::Value;
use toml_edit::{Array, DocumentMut, InlineTable, Item, Table, TableLike};

use crate::{
    Refused, check,
    definition::{DEFINITION, Kind, Node},
    folders::Folders,
    migrate, not_toml, parse, parsed,
};

/// One change: the way to the key, such as `["audio", "voice"]`, and its new value.
pub type Change<'a> = (&'a [&'a str], Value);

/// Returns `text`, the content of a settings file, with `changes` in it.
///
/// A value that is the default is not written, and the one it replaces is taken out, so that the
/// default of a later release reaches the install. Every line that is not about a changed key stays
/// as it is, comments too, and so does a key that has its new value already, the default or not. A table of the user's own names changes entry by entry. An
/// older file is brought up to date the same way.
///
/// # Errors
///
/// The file, or what it would become, is not valid: two changes can each be right alone and wrong
/// together.
pub fn changed(text: &str, changes: &[Change<'_>], folders: &Folders) -> Result<String, Refused> {
    let old = parse(text, folders)?;
    let mut written = text.to_owned();
    for (way, value) in &old.migration.changes {
        let way: Vec<_> = way.iter().map(String::as_str).collect();
        written = match value {
            Some(value) => with(&written, &way, value)?,
            None => without(&written, &way)?,
        };
    }
    for (path, value) in changes {
        let is_default = shipped(path, folders).is_some_and(|shipped| same(&shipped, value));
        let is_there = says(&written, path)?.is_some_and(|now| same(&now, value));
        written = if value.is_null() || (is_default && !is_there) {
            without(&written, path)?
        } else {
            set(&written, path, value)?
        };
    }
    if !parsed(&written)?.contains_key("schema_version") {
        written = with_schema(&written);
    }
    parse(&written, folders)?;
    Ok(written)
}

/// What the key at `path` says, if it is there.
fn says(text: &str, path: &[&str]) -> Result<Option<Value>, Refused> {
    let file = parsed(text)?;
    let mut item = Some(file.as_item());
    for name in path {
        item = item.and_then(|item| item.as_table_like()?.get(name));
    }
    Ok(item.map(from_toml))
}

/// Makes the key at `path` say `value`, and leaves alone what says it already.
fn set(text: &str, path: &[&str], value: &Value) -> Result<String, Refused> {
    let now = says(text, path)?;
    if now.as_ref().is_some_and(|now| same(now, value)) {
        return Ok(text.to_owned());
    }
    let Some(new) = value.as_object().filter(|new| !new.is_empty()) else {
        return with(text, path, value);
    };
    let mut written = text.to_owned();
    if let Some(Value::Object(now)) = &now {
        for name in now.keys().filter(|name| !new.contains_key(*name)) {
            written = without(&written, &[path, &[name]].concat())?;
        }
    } else if now.is_some() {
        written = without(&written, path)?;
    }
    for (name, value) in new {
        written = set(&written, &[path, &[name]].concat(), value)?;
    }
    Ok(written)
}

/// Gives the key at `path` a value.
fn with(text: &str, path: &[&str], value: &Value) -> Result<String, Refused> {
    let mut file = parsed(text)?;
    let Some((key, sections)) = path.split_last() else {
        return Ok(text.to_owned());
    };
    let mut table: &mut dyn TableLike = file.as_table_mut();
    for name in sections {
        let made = table.entry(name).or_insert_with(|| {
            let mut table = Table::new();
            table.set_implicit(true); // no `[audio]` line above `[audio.rvc]` alone
            Item::Table(table)
        });
        if !made.is_table_like() {
            *made = toml_edit::table();
        }
        table = made.as_table_like_mut().expect("made a table just now");
    }
    let mut new = as_toml(value);
    match table.get_mut(key) {
        Some(item) => {
            // The comment behind the old value belongs to the key.
            if let Some(old) = item.as_value() {
                *new.decor_mut() = old.decor().clone();
            }
            *item = Item::Value(new);
        }
        None => {
            table.insert(key, Item::Value(new));
            if sections.is_empty() {
                set_apart(&mut file);
            }
        }
    }
    Ok(file.to_string())
}

/// Puts an empty line before the first section, as there is one before each new section.
fn set_apart(file: &mut DocumentMut) {
    let mut items = file.as_table_mut().iter_mut();
    let Some(first) = items.find_map(|(_, item)| item.as_table_mut()) else {
        return;
    };
    let above = first.decor().prefix().and_then(|above| above.as_str());
    let above = above.unwrap_or_default().to_owned();
    if !above.starts_with('\n') {
        first.decor_mut().set_prefix(format!("\n{above}"));
    }
}

/// Takes the key at `path` out, with the comment behind it. Every other line stays as it is, the
/// comments above the key too, which may be about more than this one.
fn without(text: &str, path: &[&str]) -> Result<String, Refused> {
    let file = toml_edit::Document::parse(text);
    let file = file.map_err(|error| not_toml(text, &error))?;
    let Some((key, sections)) = path.split_last() else {
        return Ok(text.to_owned());
    };
    let mut section = file.as_item();
    for name in sections {
        match section.as_table_like().and_then(|table| table.get(name)) {
            Some(below) => section = below,
            None => return Ok(text.to_owned()),
        }
    }
    let found = section
        .as_table_like()
        .and_then(|table| table.get_key_value(key));
    let Some((name, item)) = found else {
        return Ok(text.to_owned());
    };
    if let (Some(name), Some(value), Item::Table(_)) = (name.span(), item.span(), section)
        && item.is_value()
    {
        let begin = text[..name.start].rfind('\n').map_or(0, |at| at + 1);
        let end = text[value.end..].find('\n');
        let end = end.map_or(text.len(), |at| value.end + at + 1);
        return Ok(format!("{}{}", &text[..begin], &text[end..]));
    }
    let mut file = parsed(text)?;
    let mut table: Option<&mut dyn TableLike> = Some(file.as_table_mut());
    for name in sections {
        table = table.and_then(|table| table.get_mut(name)?.as_table_like_mut());
    }
    table.and_then(|table| table.remove(key));
    Ok(file.to_string())
}

/// The default at `path`, or `None` for an entry of a table of the user's own names.
fn shipped(path: &[&str], folders: &Folders) -> Option<Value> {
    let mut node: &Node = &DEFINITION.settings;
    for name in path {
        let Kind::Section { keys, .. } = &node.kind else {
            return None;
        };
        node = keys.get(name)?;
    }
    Some(check::shipped(node, folders))
}

/// Whether two values are equal, `5` and `5.0` too.
fn same(one: &Value, other: &Value) -> bool {
    match (one, other) {
        (Value::Number(one), Value::Number(other)) => one.as_f64() == other.as_f64(),
        (Value::Array(one), Value::Array(other)) => {
            one.len() == other.len() && one.iter().zip(other).all(|(one, other)| same(one, other))
        }
        (Value::Object(one), Value::Object(other)) => {
            let held = |(name, value): (&String, &Value)| {
                other.get(name).is_some_and(|other| same(value, other))
            };
            one.len() == other.len() && one.iter().all(held)
        }
        _ => one == other,
    }
}

/// What an item says, without how it is written. A date is no setting and becomes null.
fn from_toml(item: &Item) -> Value {
    if let Some(table) = item.as_table_like() {
        let entries = table
            .iter()
            .map(|(name, item)| (name.to_owned(), from_toml(item)));
        return Value::Object(entries.collect());
    }
    let from_value = |value: &toml_edit::Value| from_toml(&Item::Value(value.clone()));
    match item.as_value() {
        Some(toml_edit::Value::String(text)) => text.value().as_str().into(),
        Some(toml_edit::Value::Integer(whole)) => (*whole.value()).into(),
        Some(toml_edit::Value::Float(number)) => (*number.value()).into(),
        Some(toml_edit::Value::Boolean(choice)) => (*choice.value()).into(),
        Some(toml_edit::Value::Array(all)) => all.iter().map(from_value).collect(),
        _ => Value::Null,
    }
}

fn as_toml(value: &Value) -> toml_edit::Value {
    match value {
        Value::Null => "".into(),
        Value::Bool(choice) => (*choice).into(),
        Value::Number(number) => match number.as_i64() {
            Some(whole) => whole.into(),
            None => number.as_f64().unwrap_or_default().into(),
        },
        Value::String(text) => text.as_str().into(),
        Value::Array(all) => all.iter().map(as_toml).collect::<Array>().into(),
        Value::Object(named) => {
            let entries = named.iter().filter(|(_, value)| !value.is_null());
            let entries = entries.map(|(name, value)| (name.as_str(), as_toml(value)));
            entries.collect::<InlineTable>().into()
        }
    }
}

/// Puts the schema version first, under the comments the file begins with.
fn with_schema(text: &str) -> String {
    let comments = text.split_inclusive('\n');
    let comments = comments.take_while(|line| line.starts_with('#'));
    let (above, below) = text.split_at(comments.map(str::len).sum());
    let line_end = if above.is_empty() || above.ends_with('\n') {
        ""
    } else {
        "\n"
    };
    let gap = if below.starts_with(['[', '#']) {
        "\n"
    } else {
        ""
    };
    let version = migrate::newest();
    format!("{above}{line_end}schema_version = {version}\n{gap}{below}")
}
