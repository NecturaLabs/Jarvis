//! Holds a file against the definition: every value checked, every missing one filled in.
//!
//! What is accepted, and the words for what is not, are those of the Python reader before it.

use std::fmt;

use regex::Regex;
use serde_json::{Map, Number, Value};
use toml_edit::{Item, TableLike};

use crate::{
    definition::{DEFINITION, Kind, Limits, Named, Node, Numbered, Rule},
    folders::{self, Folders},
    rules, words,
};

/// One thing that is wrong, and where.
#[derive(Debug)]
struct Problem {
    /// `None` for the file as a whole.
    at: Option<String>,
    /// The same with `*` for a name of the user's own.
    key: String,
    kind: &'static str,
    said: String,
}

/// Everything that is wrong with a file.
#[derive(Debug, Default)]
pub struct Problems(Vec<Problem>);

impl Problems {
    /// The keys that are wrong, with `*` for a name of the user's own.
    pub fn keys(&self) -> impl Iterator<Item = &str> {
        self.0.iter().map(|problem| problem.key.as_str())
    }

    /// What is wrong with each of them.
    pub fn reasons(&self) -> impl Iterator<Item = &str> {
        let said = self.0.iter().map(|problem| problem.said.as_str());
        said.map(|said| said.strip_prefix("Value error, ").unwrap_or(said))
    }
}

impl fmt::Display for Problems {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        let many = if self.0.len() == 1 { "" } else { "s" };
        write!(to, "{} validation error{many} for Config", self.0.len())?;
        for Problem { at, kind, said, .. } in &self.0 {
            if let Some(at) = at {
                write!(to, "\n{at}")?;
            }
            write!(to, "\n  {said} [type={kind}]")?;
            if !DEFINITION.unlinked.iter().any(|one| one == kind) {
                let link = &DEFINITION.link;
                write!(to, "\n    For further information visit {link}{kind}")?;
            }
        }
        Ok(())
    }
}

/// Reads a whole file, which must be of the newest schema version.
pub fn read(file: &dyn TableLike, folders: &Folders) -> Result<Map<String, Value>, Problems> {
    let mut check = Check {
        folders,
        at: Vec::new(),
        key: Vec::new(),
        found: Vec::new(),
        in_named: false,
    };
    match check.section(&DEFINITION.settings, Some(file), false) {
        Some(Value::Object(values)) if check.found.is_empty() => Ok(values),
        _ => Err(Problems(check.found)),
    }
}

struct Check<'a> {
    folders: &'a Folders,
    /// Where in the file this is.
    at: Vec<String>,
    key: Vec<String>,
    found: Vec<Problem>,
    /// Inside a table of the user's own names, whose unset keys are left out.
    in_named: bool,
}

/// What a value in a file is.
enum Given<'a> {
    Bool(bool),
    Int(i64),
    Float(f64),
    Text(&'a str),
    Other,
}

fn given(item: &Item) -> Given<'_> {
    if let Some(text) = item.as_str() {
        Given::Text(text)
    } else if let Some(whole) = item.as_integer() {
        Given::Int(whole)
    } else if let Some(number) = item.as_float() {
        Given::Float(number)
    } else if let Some(choice) = item.as_bool() {
        Given::Bool(choice)
    } else {
        Given::Other
    }
}

impl Check<'_> {
    fn problem(&mut self, kind: &'static str, filled: &[(&str, &str)]) {
        self.found.push(Problem {
            at: (!self.at.is_empty()).then(|| self.at.join(".")),
            key: self.key.join("."),
            kind,
            said: DEFINITION.say(kind, filled),
        });
    }

    /// Goes on at `name`, which is one of the contract's.
    fn within<T>(&mut self, name: &str, then: impl FnOnce(&mut Self) -> T) -> T {
        self.at_name(name, name, then)
    }

    /// Goes on at a name that is the user's own, or a place in a list.
    fn within_own<T>(&mut self, name: &str, then: impl FnOnce(&mut Self) -> T) -> T {
        self.at_name(name, "*", then)
    }

    fn at_name<T>(&mut self, name: &str, key: &str, then: impl FnOnce(&mut Self) -> T) -> T {
        // As Pydantic shows a name that looks like a way to a key.
        self.at.push(if name.contains('.') {
            format!("`{name}`")
        } else {
            name.to_owned()
        });
        self.key.push(key.to_owned());
        let done = then(self);
        self.at.pop();
        self.key.pop();
        done
    }

    /// `None` when something is wrong with it, which `found` then says.
    fn value(&mut self, node: &Node, item: &Item, strict: bool) -> Option<Value> {
        let strict = strict || node.limits.strict;
        let value = match &node.kind {
            Kind::Section { called, .. } => {
                let Some(table) = item.as_table_like() else {
                    self.problem("model_type", &[("called", called)]);
                    return None;
                };
                return self.section(node, Some(table), strict);
            }
            Kind::Bool => Value::Bool(self.boolean(&given(item), strict)?),
            Kind::Int => {
                let whole = self.whole(&given(item), strict)?;
                self.bounds(&node.limits, whole as f64)?;
                whole.into()
            }
            Kind::Float => {
                let number = self.number(&given(item), strict)?;
                self.bounds(&node.limits, number)?;
                Number::from_f64(number).map_or(Value::Null, Value::Number)
            }
            Kind::Text => self.text(&node.limits, item)?.into(),
            Kind::Path => {
                let Given::Text(path) = given(item) else {
                    self.problem("path_type", &[]);
                    return None;
                };
                folders::pure(path).into()
            }
            Kind::Choice { of } => match given(item) {
                Given::Text(text) if of.iter().any(|one| one == text) => text.into(),
                _ => {
                    self.problem("literal_error", &[("choices", &listed(of))]);
                    return None;
                }
            },
            Kind::Either { of } => self.either(of, item, strict)?,
            Kind::List { of } => self.list(node, of, item, strict)?,
            Kind::Named { name, of } => self.named(node, name.as_deref(), of, item, strict)?,
        };
        self.kept(&node.rules, value)
    }

    /// The value after every rule on it, or `None` when it breaks one.
    fn kept(&mut self, rules: &[Rule], mut value: Value) -> Option<Value> {
        for rule in rules {
            // A limit that comes after a rule has other words than the one of a text.
            if let Rule::With(Numbered::MinLength(_) | Numbered::MaxLength(_)) = rule {
                let length = value.as_str().map_or(0, |text| text.chars().count());
                let (least, most) = match rule {
                    Rule::With(Numbered::MinLength(least)) => (Some(*least), None),
                    Rule::With(Numbered::MaxLength(most)) => (None, Some(*most)),
                    _ => (None, None),
                };
                self.length("Value", least, most, length)?;
                continue;
            }
            match rules::of_value(rule, value, &self.at.join("."), self.folders) {
                Ok(kept) => value = kept,
                Err(why) => {
                    self.problem("value_error", &[("why", &why)]);
                    return None;
                }
            }
        }
        Some(value)
    }

    fn section(
        &mut self,
        node: &Node,
        table: Option<&dyn TableLike>,
        strict: bool,
    ) -> Option<Value> {
        let Kind::Section {
            keys, strict: own, ..
        } = &node.kind
        else {
            unreachable!("only called with a section");
        };
        let strict = strict || *own;
        let rules = node.rules.iter().filter_map(|rule| match rule {
            Rule::Called(name) => Some(name.as_str()),
            Rule::With(_) => None,
        });
        let (before, after): (Vec<_>, Vec<_>) = rules.partition(|name| *name == "replaced_keys");
        if !before.is_empty()
            && let Some(why) = table.and_then(rules::replaced)
        {
            self.problem("value_error", &[("why", &why)]);
            return None;
        }
        let problems = self.found.len();
        let mut values = self.fields(keys, table, strict);
        self.extras(keys, table);
        if self.found.len() > problems {
            return None;
        }
        for name in after {
            if let Err(why) = rules::of_section(name, &mut values, self.folders) {
                self.problem("value_error", &[("why", &why)]);
                return None;
            }
        }
        Some(Value::Object(values))
    }

    fn fields(
        &mut self,
        keys: &Named<Node>,
        table: Option<&dyn TableLike>,
        strict: bool,
    ) -> Map<String, Value> {
        let mut values = Map::new();
        for (name, node) in &keys.0 {
            let item = table.and_then(|table| table.get(name));
            let value = self.within(name, |check| match item {
                Some(item) => check.value(node, item, strict),
                None if node.required => {
                    check.problem("missing", &[]);
                    None
                }
                None if matches!(node.kind, Kind::Section { .. }) && node.default.is_none() => {
                    check.section(node, None, strict)
                }
                None => Some(shipped(node, check.folders)),
            });
            match value {
                Some(Value::Null) if self.in_named => {}
                Some(value) => {
                    values.insert(name.clone(), value);
                }
                None => {}
            }
        }
        values
    }

    fn extras(&mut self, keys: &Named<Node>, table: Option<&dyn TableLike>) {
        for (name, _) in table.into_iter().flat_map(TableLike::iter) {
            if keys.get(name).is_none() {
                self.within_own(name, |check| check.problem("extra_forbidden", &[]));
            }
        }
    }

    fn boolean(&mut self, given: &Given<'_>, strict: bool) -> Option<bool> {
        let read = match given {
            Given::Bool(choice) => return Some(*choice),
            _ if strict => Err("bool_type"),
            Given::Text(text) => match text.to_ascii_lowercase().as_str() {
                "1" | "true" | "t" | "yes" | "y" | "on" => Ok(true),
                "0" | "false" | "f" | "no" | "n" | "off" => Ok(false),
                _ => Err("bool_parsing"),
            },
            Given::Int(1) => Ok(true),
            Given::Int(0) => Ok(false),
            Given::Int(_) => Err("bool_parsing"),
            Given::Float(number) if *number == 1.0 => Ok(true),
            Given::Float(number) if *number == 0.0 => Ok(false),
            Given::Float(number) if number.fract() == 0.0 && is_whole(*number) => {
                Err("bool_parsing")
            }
            Given::Float(_) | Given::Other => Err("bool_type"),
        };
        self.or_problem(read)
    }

    fn whole(&mut self, given: &Given<'_>, strict: bool) -> Option<i64> {
        let read = match given {
            Given::Int(whole) => return Some(*whole),
            _ if strict => Err("int_type"),
            Given::Bool(choice) => Ok((*choice).into()),
            Given::Float(number) if !number.is_finite() => Err("finite_number"),
            Given::Float(number) if number.fract() != 0.0 => Err("int_from_float"),
            Given::Float(number) if !is_whole(*number) => Err("int_parsing_size"),
            Given::Float(number) => Ok(*number as i64),
            Given::Text(text) => whole_in(text).ok_or("int_parsing"),
            Given::Other => Err("int_type"),
        };
        self.or_problem(read)
    }

    fn number(&mut self, given: &Given<'_>, strict: bool) -> Option<f64> {
        let read = match given {
            Given::Float(number) => return Some(*number),
            Given::Int(whole) => return Some(*whole as f64),
            _ if strict => Err("float_type"),
            Given::Bool(choice) => Ok(f64::from(u8::from(*choice))),
            Given::Text(text) => number_in(text).ok_or("float_parsing"),
            Given::Other => Err("float_type"),
        };
        self.or_problem(read)
    }

    fn or_problem<T>(&mut self, read: Result<T, &'static str>) -> Option<T> {
        read.map_err(|kind| self.problem(kind, &[])).ok()
    }

    fn bounds(&mut self, limits: &Limits, number: f64) -> Option<()> {
        // Not `number > limit`: what is no number at all is past every limit.
        let past = [
            (
                "less_than_equal",
                limits.max,
                number <= limits.max.unwrap_or(number),
            ),
            (
                "less_than",
                limits.below,
                limits.below.is_none_or(|limit| number < limit),
            ),
            (
                "greater_than_equal",
                limits.min,
                number >= limits.min.unwrap_or(number),
            ),
            (
                "greater_than",
                limits.above,
                limits.above.is_none_or(|limit| number > limit),
            ),
        ];
        for (kind, limit, held) in past {
            if let Some(limit) = limit
                && !held
            {
                self.problem(kind, &[("limit", &limit.to_string())]);
                return None;
            }
        }
        Some(())
    }

    fn text(&mut self, limits: &Limits, item: &Item) -> Option<String> {
        let Given::Text(text) = given(item) else {
            self.problem("string_type", &[]);
            return None;
        };
        if let Some(most) = limits.max_length
            && text.chars().count() > most
        {
            let many = if most == 1 { "" } else { "s" };
            self.problem(
                "string_too_long",
                &[("limit", &most.to_string()), ("s", many)],
            );
            return None;
        }
        if let Some(pattern) = &limits.pattern {
            let form = Regex::new(pattern).expect("the patterns of the contract are tested");
            if !form.is_match(text) {
                self.problem("string_pattern_mismatch", &[("limit", pattern)]);
                return None;
            }
        }
        Some(text.to_owned())
    }

    fn length(
        &mut self,
        what: &str,
        least: Option<usize>,
        most: Option<usize>,
        length: usize,
    ) -> Option<()> {
        let few = least.filter(|&least| length < least);
        let many = most.filter(|&most| length > most);
        let (kind, limit) = match (few, many) {
            (Some(least), _) => ("too_short", least),
            (_, Some(most)) => ("too_long", most),
            _ => return Some(()),
        };
        let plural = if limit == 1 { "" } else { "s" };
        let length = match what {
            "Dictionary" if many.is_some() => "more".into(), // it was not counted to its end
            _ => length.to_string(),
        };
        let limit = limit.to_string();
        let filled = [
            ("what", what),
            ("limit", limit.as_str()),
            ("s", plural),
            ("length", length.as_str()),
        ];
        self.problem(kind, &filled);
        None
    }

    fn either(&mut self, of: &[Node], item: &Item, strict: bool) -> Option<Value> {
        let problems = self.found.len();
        for node in of {
            let kind = match &node.kind {
                Kind::Choice { of } => format!("literal[{}]", listed(of)),
                _ if node.limits.min.is_some() => "constrained-float".into(),
                _ => "float".into(),
            };
            if let Some(value) = self.within_own(&kind, |check| check.value(node, item, strict)) {
                self.found.truncate(problems);
                return Some(value);
            }
        }
        None
    }

    fn list(&mut self, node: &Node, of: &Node, item: &Item, strict: bool) -> Option<Value> {
        let is_tuple = node
            .rules
            .iter()
            .any(|rule| matches!(rule, Rule::With(Numbered::EachOneLine(_))));
        // An array of tables is a list, too.
        let items: Vec<Item> = if let Some(array) = item.as_array() {
            array.iter().cloned().map(Item::Value).collect()
        } else if let Some(tables) = item.as_array_of_tables() {
            tables.iter().cloned().map(Item::Table).collect()
        } else {
            self.problem(if is_tuple { "tuple_type" } else { "list_type" }, &[]);
            return None;
        };
        self.length("List", None, node.limits.max_length, items.len())?;
        let problems = self.found.len();
        let mut values = Vec::with_capacity(items.len());
        for (place, item) in items.iter().enumerate() {
            let value = self.within_own(&place.to_string(), |check| check.value(of, item, strict));
            values.extend(value);
        }
        if self.found.len() > problems {
            return None;
        }
        self.length("List", node.limits.min_length, None, items.len())?;
        Some(Value::Array(values))
    }

    fn named(
        &mut self,
        node: &Node,
        name: Option<&Node>,
        of: &Node,
        item: &Item,
        strict: bool,
    ) -> Option<Value> {
        let Some(table) = item.as_table_like() else {
            self.problem("dict_type", &[]);
            return None;
        };
        let outside = std::mem::replace(&mut self.in_named, true);
        let problems = self.found.len();
        let mut values = Map::new();
        let most = node.limits.max_length.unwrap_or(usize::MAX);
        for (key, item) in table.iter() {
            if values.len() > most {
                break;
            }
            self.within_own(key, |check| {
                let asked = Item::Value(key.into());
                let known = name.is_none_or(|name| {
                    let read = check.within_own("[key]", |check| check.value(name, &asked, strict));
                    read.is_some()
                });
                if let Some(value) = check.value(of, item, strict)
                    && known
                {
                    values.insert(key.to_owned(), value);
                }
            });
        }
        self.in_named = outside;
        if values.len() > most {
            self.found.truncate(problems); // it says no more about a table that is too long
            self.length("Dictionary", None, Some(most), values.len())?;
        }
        if self.found.len() > problems {
            return None;
        }
        self.length("Dictionary", node.limits.min_length, None, table.len())?;
        Some(Value::Object(values))
    }
}

/// The value a key has when the file does not name it.
pub fn shipped(node: &Node, folders: &Folders) -> Value {
    if let Kind::Section { keys, .. } = &node.kind {
        let of = |(name, key): &(String, Node)| {
            let own = node.default.as_ref().and_then(|own| own.get(name));
            let value = own.cloned().unwrap_or_else(|| shipped(key, folders));
            (name.clone(), value)
        };
        return Value::Object(keys.0.iter().map(of).collect());
    }
    let value = node.default.clone().unwrap_or_default();
    match (&node.kind, &value) {
        (Kind::Path, Value::String(path)) => folders::pure(path).into(),
        (Kind::Path, Value::Object(under)) => {
            let below = under.get("data_home").and_then(Value::as_str);
            let folder = folders.data.join(below.unwrap_or_default());
            folders::pure(&folder.to_string_lossy()).into()
        }
        _ => value,
    }
}

/// `'a', 'b' or 'c'`
fn listed(choices: &[String]) -> String {
    let quoted: Vec<_> = choices.iter().map(|one| words::quoted(one)).collect();
    match quoted.split_last() {
        Some((last, before)) if !before.is_empty() => format!("{} or {last}", before.join(", ")),
        _ => quoted.concat(),
    }
}

/// Whether 64 bits hold a number that has no fraction.
fn is_whole(number: f64) -> bool {
    number.abs() < 2f64.powi(63)
}

/// A number with an underscore between two of its characters left out.
fn joined(text: &str) -> Option<String> {
    let lone = text.starts_with('_') || text.ends_with('_') || text.contains("__");
    (!lone).then(|| text.replace('_', ""))
}

/// `16`, `+16`, `1_000` and `16.0`. One past what 64 bits hold is the furthest they do.
fn whole_in(text: &str) -> Option<i64> {
    let text = text.trim();
    let (furthest, digits) = match text.strip_prefix('-') {
        Some(digits) => (i64::MIN, digits),
        None => (i64::MAX, text.strip_prefix('+').unwrap_or(text)),
    };
    let whole = match digits.split_once('.') {
        Some((whole, rest)) if !rest.is_empty() && rest.bytes().all(|byte| byte == b'0') => whole,
        Some(_) => return None,
        None => digits,
    };
    let digits = joined(whole)?;
    if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    let sign = if furthest < 0 { "-" } else { "" };
    Some(format!("{sign}{digits}").parse().unwrap_or(furthest))
}

pub(crate) fn number_in(text: &str) -> Option<f64> {
    joined(text.trim())?.parse().ok()
}
