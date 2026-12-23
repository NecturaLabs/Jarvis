//! JSON as Python's `json.dumps` writes it, so that a reply is the same bytes whoever answers.

use std::fmt::Write as _;

use serde_json::{Number, Value};
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

/// Writes `value` with a space after each comma and colon, and in ASCII alone.
pub fn dumps(value: &Value) -> String {
    let mut out = String::new();
    write(&mut out, value, None, true);
    out
}

/// The same with every letter as it is, as with `ensure_ascii=False`.
pub fn dumps_letters(value: &Value) -> String {
    let mut out = String::new();
    write(&mut out, value, None, false);
    out
}

/// Writes `value` with each entry on a line of its own, one space further in than what holds it.
pub fn indented(value: &Value) -> String {
    let mut out = String::new();
    write(&mut out, value, Some(0), true);
    out
}

/// The one form of a value that a digest is made of: names in order, no spaces, ASCII alone. As with
/// `sort_keys=True` and `separators=(",", ":")`.
pub fn canonical(value: &Value) -> String {
    let mut out = String::new();
    write_dense(&mut out, value, true);
    out
}

/// Without spaces and in ASCII alone, the names in their own order. As with `separators=(",", ":")`.
pub fn compact(value: &Value) -> String {
    let mut out = String::new();
    write_dense(&mut out, value, false);
    out
}

fn write_dense(out: &mut String, value: &Value, in_order: bool) {
    match value {
        Value::Array(items) => {
            out.push('[');
            for (at, item) in items.iter().enumerate() {
                if at > 0 {
                    out.push(',');
                }
                write_dense(out, item, in_order);
            }
            out.push(']');
        }
        Value::Object(items) => {
            let mut items: Vec<_> = items.iter().collect();
            if in_order {
                items.sort_unstable_by_key(|(name, _)| *name);
            }
            out.push('{');
            for (at, (name, item)) in items.into_iter().enumerate() {
                if at > 0 {
                    out.push(',');
                }
                write_words(out, name, true);
                out.push(':');
                write_dense(out, item, in_order);
            }
            out.push('}');
        }
        _ => write(out, value, None, true),
    }
}

/// JSON in which each escape of half a character, which a cut text leaves behind, is U+FFFD instead.
/// Nothing when there is none.
pub fn whole_characters(body: &[u8]) -> Option<Vec<u8>> {
    let mut fixed = body.to_vec();
    let unit = |at: usize| {
        let escape = body.get(at..at + 6)?;
        let digits = std::str::from_utf8(escape.strip_prefix(b"\\u")?).ok()?;
        u16::from_str_radix(digits, 16).ok()
    };
    let (mut at, mut changed) = (0, false);
    while at < body.len() {
        if body[at] != b'\\' {
            at += 1;
            continue;
        }
        at += match (unit(at), unit(at + 6)) {
            (Some(0xd800..=0xdbff), Some(0xdc00..=0xdfff)) => 12,
            (Some(0xd800..=0xdfff), _) => {
                fixed[at..at + 6].copy_from_slice(b"\\ufffd");
                changed = true;
                6
            }
            _ => 2,
        };
    }
    changed.then_some(fixed)
}

/// What stands before an entry, or before the end of a list or an object: a new line with `depth`
/// spaces, else what `inline` says.
fn gap(out: &mut String, depth: Option<usize>, inline: &str) {
    match depth {
        Some(depth) => {
            let _ = write!(out, "\n{:depth$}", "");
        }
        None => out.push_str(inline),
    }
}

fn write(out: &mut String, value: &Value, depth: Option<usize>, ascii: bool) {
    let inner = depth.map(|depth| depth + 1);
    let comma = if depth.is_some() { "," } else { "" };
    let before = |out: &mut String, at: usize| {
        if at > 0 {
            out.push_str(comma);
        }
        gap(out, inner, if at > 0 { ", " } else { "" });
    };
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(yes) => out.push_str(if *yes { "true" } else { "false" }),
        Value::Number(number) => write_number(out, number),
        Value::String(words) => write_words(out, words, ascii),
        Value::Array(items) => {
            out.push('[');
            for (at, item) in items.iter().enumerate() {
                before(out, at);
                write(out, item, inner, ascii);
            }
            if !items.is_empty() {
                gap(out, depth, "");
            }
            out.push(']');
        }
        Value::Object(items) => {
            out.push('{');
            for (at, (name, item)) in items.iter().enumerate() {
                before(out, at);
                write_words(out, name, ascii);
                out.push_str(": ");
                write(out, item, inner, ascii);
            }
            if !items.is_empty() {
                gap(out, depth, "");
            }
            out.push('}');
        }
    }
}

fn write_number(out: &mut String, number: &Number) {
    match number.as_f64().filter(|_| number.is_f64()) {
        Some(float) => out.push_str(&repr(float)),
        None => {
            let _ = write!(out, "{number}"); // to a string, which takes everything
        }
    }
}

/// A float as Python writes it: the shortest digits that read back as it, and an exponent for the
/// very large and very small.
pub fn repr(float: f64) -> String {
    if !float.is_finite() {
        return if float.is_nan() {
            "nan".into()
        } else {
            float.to_string()
        };
    }
    let plain = format!("{float:?}");
    let size = float.abs();
    if float == 0.0 || (1e-4..1e16).contains(&size) {
        let whole = format!("{float}");
        return if whole.contains('.') {
            whole
        } else {
            whole + ".0"
        };
    }
    let (digits, exponent) = plain.split_once('e').map_or_else(
        || {
            let written = format!("{float:e}");
            let (digits, exponent) = written.split_once('e').unwrap_or((&written, "0"));
            (digits.to_owned(), exponent.to_owned())
        },
        |(digits, exponent)| {
            let digits = digits.strip_suffix(".0").unwrap_or(digits);
            (digits.to_owned(), exponent.to_owned())
        },
    );
    let (sign, exponent) = match exponent.strip_prefix('-') {
        Some(rest) => ('-', rest),
        None => ('+', exponent.as_str()),
    };
    format!("{digits}e{sign}{exponent:0>2}")
}

/// `str.isprintable`, for one character.
pub fn is_printable(letter: char) -> bool {
    use GeneralCategoryGroup::{Other, Separator};
    letter == ' ' || !matches!(letter.general_category_group(), Other | Separator)
}

/// A text as `repr` shows it.
pub fn quoted(words: &str) -> String {
    let quote = if words.contains('\'') && !words.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut shown = String::from(quote);
    for letter in words.chars() {
        match letter {
            '\n' => shown.push_str("\\n"),
            '\r' => shown.push_str("\\r"),
            '\t' => shown.push_str("\\t"),
            '\\' => shown.push_str("\\\\"),
            _ if letter == quote => shown.extend(['\\', letter]),
            _ if is_printable(letter) => shown.push(letter),
            _ => match u32::from(letter) {
                code @ 0..=0xff => shown.push_str(&format!("\\x{code:02x}")),
                code @ 0x100..=0xffff => shown.push_str(&format!("\\u{code:04x}")),
                code => shown.push_str(&format!("\\U{code:08x}")),
            },
        }
    }
    shown.push(quote);
    shown
}

fn write_words(out: &mut String, words: &str, ascii: bool) {
    out.push('"');
    for letter in words.chars() {
        match letter {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(letter),
            '\u{7f}'.. if !ascii => out.push(letter),
            _ => {
                for unit in letter.encode_utf16(&mut [0; 2]) {
                    let _ = write!(out, "\\u{unit:04x}");
                }
            }
        }
    }
    out.push('"');
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn it_writes_what_python_writes() {
        // Left: what `json.dumps(json.loads(it))` gives back unchanged.
        for text in [
            r#"{"b": [1, -2, true, null], "a": {}, "c": []}"#,
            r#""\u00e9\ud83d\ude00\u007f\u0000 \"\\/\n\r\t\b\f~""#,
            "[1734870000.123456, 0.1, 1.0, -0.0, 100000.0, 0.0001, 1e-05, 1.5e-07]",
            "[1e+16, 1.2345e+22, 1234567890123456.0, 5e-324, 1.7976931348623157e+308]",
            "[18446744073709551615, -9223372036854775808]",
        ] {
            let read: Value = serde_json::from_str(text).unwrap();
            assert_eq!(dumps(&read), text);
        }
        let letters = "\"\u{e9}\u{1f600}\u{7f}\\u0000\\u001f\"";
        let read: Value = serde_json::from_str(letters).unwrap();
        assert_eq!(dumps_letters(&read), letters);
    }

    #[test]
    fn a_digest_is_made_of_one_form() {
        let read: Value =
            serde_json::from_str(r#"{"b": [1, {"d": 1.0, "c": "é"}], "a": {}}"#).unwrap();
        assert_eq!(
            canonical(&read),
            r#"{"a":{},"b":[1,{"c":"\u00e9","d":1.0}]}"#
        );
        assert_eq!(compact(&read), r#"{"b":[1,{"d":1.0,"c":"\u00e9"}],"a":{}}"#);
        let odd = [f64::NAN, f64::INFINITY, f64::NEG_INFINITY].map(repr);
        assert_eq!(odd, ["nan", "inf", "-inf"]);
    }

    #[test]
    fn it_indents_as_python_does() {
        let text = "{\n \"a\": [\n  1,\n  {}\n ],\n \"b\": {\n  \"c\": []\n }\n}";
        let read: Value = serde_json::from_str(text).unwrap();
        assert_eq!(indented(&read), text);
    }
}
