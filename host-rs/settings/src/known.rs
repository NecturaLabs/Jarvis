//! Which keys of a settings file no setting has.

use std::ops::Range;

use toml_edit::{Document, Item, TableLike, Value};

use crate::definition::{DEFINITION, Kind, Node};

/// Where the values of such keys stand in the text, in their order. `None` for a text that is not TOML.
/// A key that only an older release had is one of them.
pub fn unknown_values(text: &str) -> Option<Vec<Range<usize>>> {
    let file = Document::parse(text).ok()?;
    let mut found = Vec::new();
    of_table(file.as_table(), Some(&DEFINITION.settings), &mut found);
    found.sort_by_key(|value| value.start);
    Some(found)
}

/// Whether there is a setting at this place.
pub fn is_known(way: &[impl AsRef<str>]) -> bool {
    way.iter()
        .try_fold(&DEFINITION.settings, |node, name| {
            below(node, name.as_ref())
        })
        .is_some()
}

fn below<'a>(node: &'a Node, name: &str) -> Option<&'a Node> {
    match &node.kind {
        Kind::Section { keys, .. } => keys.get(name),
        Kind::Named { of, .. } => Some(of),
        Kind::Either { of } => of.iter().find_map(|node| below(node, name)),
        _ => None,
    }
}

fn of_table(table: &dyn TableLike, node: Option<&Node>, found: &mut Vec<Range<usize>>) {
    for (name, item) in table.iter() {
        let node = node.and_then(|node| below(node, name));
        match item {
            Item::Value(value) => of_value(value, node, found),
            Item::Table(table) => of_table(table, node, found),
            Item::ArrayOfTables(tables) => {
                let node = node.and_then(each);
                tables.iter().for_each(|table| of_table(table, node, found));
            }
            Item::None => {}
        }
    }
}

fn of_value(value: &Value, node: Option<&Node>, found: &mut Vec<Range<usize>>) {
    match (value, node) {
        (Value::InlineTable(table), _) => of_table(table, node, found),
        (Value::Array(values), Some(node)) => {
            let node = Some(each(node).unwrap_or(node));
            values.iter().for_each(|value| of_value(value, node, found));
        }
        (_, None) => found.extend(value.span()),
        _ => {}
    }
}

/// What each value of a list may be.
fn each(node: &Node) -> Option<&Node> {
    match &node.kind {
        Kind::List { of } => Some(of),
        Kind::Either { of } => of.iter().find_map(each),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn unknown(text: &str) -> Vec<&str> {
        let found = unknown_values(text).unwrap();
        found.into_iter().map(|value| &text[value]).collect()
    }

    #[test]
    fn the_values_of_other_keys_are_found() {
        for (text, found) in [
            ("[audio]\nvoice = \"a\"", &[][..]),
            ("[audio]\nvoize = \"a\" # why", &["\"a\""]),
            ("audio.voize = \"a\"\naudio.voice = \"b\"", &["\"a\""]),
            ("audio = { voize = [1, 2], voice = \"b\" }", &["[1, 2]"]),
            ("[new]\na = 1\n[new.b]\nc = '''\nd'''", &["1", "'''\nd'''"]),
            ("[[new]]\na = 1\n[[new]]\na = 2", &["1", "2"]),
            ("[boundaries.classes]\nmine = \"deny\"", &[]),
            ("top = 1\n[audio]\nvoice = { x = 2 }", &["1", "2"]),
        ] {
            assert_eq!(unknown(text), found, "{text}");
        }
        assert!(unknown_values("[audio\nvoice").is_none());
    }

    #[test]
    fn a_place_is_known_or_not() {
        assert!(is_known(&["audio", "voice"]) && is_known(&["boundaries", "classes", "x"]));
        for way in [&["audio", "voize"][..], &["new"], &["audio", "voice", "x"]] {
            assert!(!is_known(way), "{way:?}");
        }
    }
}
