//! JSON of which only known fields are read. The rest is checked and dropped as it passes, so that a
//! body of many small values takes no more memory than its bytes.

use std::fmt;

use serde::{
    Deserializer as _,
    de::{DeserializeSeed, Error as _, IgnoredAny, MapAccess, SeqAccess, Visitor},
};
use serde_json::{Deserializer, Map, Result, Value, value::RawValue};

/// What an object holds of the fields that are known.
pub struct Known<'a> {
    pub fields: Vec<(&'static str, &'a RawValue)>,
    /// Whether it holds others, or one of these twice. The last one counts, as in Python.
    pub more: bool,
}

impl<'a> Known<'a> {
    /// Reads `json`, which must be one object, for `names`.
    pub fn read(json: &'a [u8], names: &[&'static str]) -> Result<Self> {
        let mut json = Deserializer::from_slice(json);
        let read = json.deserialize_map(Names(names))?;
        json.end()?;
        Ok(read)
    }

    pub fn get(&self, name: &str) -> Option<&'a RawValue> {
        let mut fields = self.fields.iter();
        fields
            .find(|(known, _)| *known == name)
            .map(|(_, raw)| *raw)
    }

    pub fn take(&mut self, name: &str) -> Option<&'a RawValue> {
        let at = self.fields.iter().position(|(known, _)| *known == name)?;
        Some(self.fields.remove(at).1)
    }

    /// The fields as values. Of a list or an object only that it is one, and whether it is empty.
    pub fn plain(self) -> Result<Map<String, Value>> {
        let fields = self.fields.into_iter().map(|(name, raw)| {
            let is_empty = || raw.get()[1..].trim_ascii_start().starts_with([']', '}']);
            let value = match raw.get().as_bytes()[0] {
                b'[' if is_empty() => Value::Array(Vec::new()),
                b'[' => Value::Array(vec![Value::Null]),
                b'{' if is_empty() => Value::Object(Map::new()),
                b'{' => Value::Object(Map::from_iter([(String::new(), Value::Null)])),
                _ => serde_json::from_str(raw.get())?,
            };
            Ok((name.to_owned(), value))
        });
        fields.collect()
    }
}

struct Names<'n>(&'n [&'static str]);

impl<'de> Visitor<'de> for Names<'_> {
    type Value = Known<'de>;

    fn expecting(&self, words: &mut fmt::Formatter<'_>) -> fmt::Result {
        words.write_str("an object")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> std::result::Result<Known<'de>, A::Error> {
        let mut known = Known {
            fields: Vec::new(),
            more: false,
        };
        while let Some(found) = map.next_key_seed(&self)? {
            let Some(name) = found else {
                map.next_value::<IgnoredAny>()?;
                known.more = true;
                continue;
            };
            known.more |= known.take(name).is_some();
            known.fields.push((name, map.next_value()?));
        }
        Ok(known)
    }
}

/// The name of a field, if it is a known one.
impl<'de> DeserializeSeed<'de> for &Names<'_> {
    type Value = Option<&'static str>;

    fn deserialize<D: serde::Deserializer<'de>>(
        self,
        name: D,
    ) -> std::result::Result<Self::Value, D::Error> {
        name.deserialize_str(self)
    }
}

impl Visitor<'_> for &Names<'_> {
    type Value = Option<&'static str>;

    fn expecting(&self, words: &mut fmt::Formatter<'_>) -> fmt::Result {
        words.write_str("a name")
    }

    fn visit_str<E>(self, name: &str) -> std::result::Result<Self::Value, E> {
        Ok(self.0.iter().find(|known| **known == name).copied())
    }
}

/// Whether `raw` is a list of which `is_good` says so of each item.
pub fn all<'a>(raw: &'a RawValue, is_good: impl FnMut(&'a RawValue) -> bool) -> bool {
    struct Items<F>(F);
    impl<'de, F: FnMut(&'de RawValue) -> bool> Visitor<'de> for Items<F> {
        type Value = ();

        fn expecting(&self, words: &mut fmt::Formatter<'_>) -> fmt::Result {
            words.write_str("a list")
        }

        fn visit_seq<A: SeqAccess<'de>>(
            mut self,
            mut list: A,
        ) -> std::result::Result<(), A::Error> {
            while let Some(item) = list.next_element()? {
                if !(self.0)(item) {
                    return Err(A::Error::custom("not a good item"));
                }
            }
            Ok(())
        }
    }
    let mut json = Deserializer::from_str(raw.get());
    json.deserialize_seq(Items(is_good)).is_ok()
}

/// Whether lists and objects are in one another more than `most` deep.
pub fn nests_deeper(json: &[u8], most: usize) -> bool {
    let (mut depth, mut in_text) = (0_usize, false);
    let mut bytes = json.iter();
    while let Some(byte) = bytes.next() {
        match byte {
            b'\\' if in_text => {
                bytes.next();
            }
            b'"' => in_text = !in_text,
            b'[' | b'{' if !in_text => {
                depth += 1;
                if depth > most {
                    return true;
                }
            }
            b']' | b'}' if !in_text => depth = depth.saturating_sub(1),
            _ => {}
        }
    }
    false
}

/// Whether all of `json` can be read as it stands: each number is finite, and no letter is half of
/// one. A check of its form alone lets both through.
pub fn can_be_read(json: &str) -> bool {
    let bytes = json.as_bytes();
    let code = |at: usize| {
        let digits = json.get(at..at + 6)?.strip_prefix("\\u")?;
        u16::from_str_radix(digits, 16).ok()
    };
    let (mut at, mut in_text) = (0, false);
    while let Some(byte) = bytes.get(at) {
        match byte {
            b'"' => in_text = !in_text,
            b'\\' => {
                match code(at) {
                    None => at += 1,
                    Some(0xd800..0xdc00) => {
                        if !matches!(code(at + 6), Some(0xdc00..0xe000)) {
                            return false;
                        }
                        at += 11;
                    }
                    Some(0xdc00..0xe000) => return false,
                    Some(_) => at += 5,
                };
            }
            b'-' | b'0'..=b'9' if !in_text => {
                let rest = &bytes[at..];
                let ends =
                    |byte: &u8| !matches!(byte, b'0'..=b'9' | b'.' | b'e' | b'E' | b'+' | b'-');
                let length = rest.iter().position(ends).unwrap_or(rest.len());
                let is_fraction = rest[..length].iter().any(|byte| b".eE".contains(byte));
                if is_fraction && serde_json::from_str::<f64>(&json[at..at + length]).is_err() {
                    return false;
                }
                at += length - 1;
            }
            _ => {}
        }
        at += 1;
    }
    true
}

/// How long `json` is as Python writes it: a space after each comma and colon, and only ASCII.
/// Numbers are taken as they stand.
pub fn length_in_python(json: &str) -> usize {
    let (mut length, mut in_text) = (0, false);
    let mut letters = json.chars();
    while let Some(letter) = letters.next() {
        length += match letter {
            '"' => {
                in_text = !in_text;
                1
            }
            '\\' => match letters.next() {
                Some('/') => 1,
                Some('u') => {
                    let code = letters.as_str().get(..4);
                    letters.nth(3);
                    match code.and_then(|code| u8::from_str_radix(code, 16).ok()) {
                        Some(b'"' | b'\\' | b'\n' | b'\r' | b'\t' | 0x08 | 0x0c) => 2,
                        Some(b' '..=b'~') => 1,
                        _ => 6,
                    }
                }
                _ => 2,
            },
            ' '..='~' if in_text => 1,
            _ if in_text => 6 * letter.len_utf16(),
            ',' | ':' => 2,
            ' ' | '\t' | '\r' | '\n' => 0,
            _ => 1,
        };
    }
    length
}

#[cfg(test)]
mod tests {
    use jarvis_program::pyjson;

    use super::*;

    #[test]
    fn only_known_fields_are_read_and_the_last_one_counts() {
        let read = |json: &'static str| Known::read(json.as_bytes(), &["a", "b"]);
        let known = read(r#"{"a": 1, "x": [{}, {}], "\u0061": [2]}"#).unwrap();
        assert!(known.more);
        assert_eq!(known.get("a").unwrap().get(), "[2]");
        assert!(known.get("b").is_none());
        assert!(!read(r#"{"b": {}, "a": "x"}"#).unwrap().more);
        for bad in [
            "[1]",
            "1",
            r#"{"a": 1} x"#,
            r#"{"a": 1, "x": [}"#,
            r#"{"x": 1"#,
        ] {
            assert!(read(bad).is_err(), "{bad}");
        }
        let plain = read(r#"{"a": [ ], "b": {"c": 1}}"#)
            .unwrap()
            .plain()
            .unwrap();
        assert_eq!(
            serde_json::json!(plain),
            serde_json::json!({"a": [], "b": {"": null}})
        );
    }

    #[test]
    fn depth_is_counted_outside_of_texts() {
        assert!(!nests_deeper(br#"[["[[[", "\"[[[[", {}]]"#, 3));
        assert!(nests_deeper(br#"[["\\", [{}]]]"#, 3));
    }

    #[test]
    fn a_length_is_what_python_would_write() {
        for json in [
            r#"[{"role":"user","content":"a, b: c \/ \" \\ \n \u00e9 \u0041 \u0022 é 😀 \ud83d\ude00"}]"#,
            "[ {\"a\" : [1,2.5,-3, true,null ] ,\n \"b\":{}, \"\u{7f}\\u007f\\u0001\":\"\\b\\t\"} ]",
        ] {
            let value: Value = serde_json::from_str(json).unwrap();
            assert_eq!(
                length_in_python(json),
                pyjson::dumps(&value).len(),
                "{json}"
            );
        }
    }

    #[test]
    fn half_a_letter_or_a_number_without_end_cannot_be_read() {
        for good in [
            r#"{"a": [-1.5e3, 0, 1e308, 99999999999999999999999], "b": "1e999 \\ud83d \" \/"}"#,
            r#"["\ud83d\ude00", "é", "\u00e9", "\\\\"]"#,
        ] {
            assert!(can_be_read(good), "{good}");
        }
        for bad in [
            "[1e999]",
            "{\"a\": -1E+400}",
            r#"["\ud83d"]"#,
            r#"["\ud83d x"]"#,
            r#"["\ud83d\u0041"]"#,
            r#"["\ude00"]"#,
            r#"["\ud83d\ud83d\ude00"]"#,
        ] {
            assert!(!can_be_read(bad), "{bad}");
        }
    }
}
