//! JSON as Python's `json.loads` takes it, which is more than `serde_json` does: `NaN`, numbers of any
//! size and half a character. A marketplace that one language reads and the other does not would have
//! guides in one of them only.

use std::collections::HashMap;

/// Of a marketplace only texts, lists and objects count.
#[derive(Clone, Debug)]
pub enum Json {
    Text(String),
    List(Vec<Json>),
    Object(HashMap<String, Json>),
    Other,
}

/// Lists and objects deeper than this are read and not kept. Nothing that counts lies there.
const KEPT: usize = 8;
/// Python takes no longer whole number from a text.
const DIGITS: usize = 4300;

/// A list or an object that is not at its end yet.
enum Open {
    List(Vec<Json>),
    Object(HashMap<String, Json>, String),
}

struct Read<'a> {
    text: &'a str,
    at: usize,
}

/// Reads `text`, or nothing when it is no JSON. However deep it nests, it takes no more of the stack.
pub fn read(text: &str) -> Option<Json> {
    let mut read = Read { text, at: 0 };
    let mut open: Vec<Open> = Vec::new();
    read.blanks();
    loop {
        // One value begins here.
        let mut value = match read.next()? {
            '"' => Json::Text(read.words()?),
            '[' => {
                read.blanks();
                if !read.takes("]") {
                    open.push(Open::List(Vec::new()));
                    continue;
                }
                Json::List(Vec::new())
            }
            '{' => {
                read.blanks();
                if !read.takes("}") {
                    let key = read.key()?;
                    open.push(Open::Object(HashMap::new(), key));
                    continue;
                }
                Json::Object(HashMap::new())
            }
            first => read.other(first)?,
        };
        // It may end what it is in, and that what it is in.
        loop {
            read.blanks();
            if open.len() > KEPT {
                value = Json::Other;
            }
            match open.last_mut() {
                None => return (read.at == text.len()).then_some(value),
                Some(Open::List(all)) => {
                    all.push(value);
                    if read.takes(",") {
                        read.blanks();
                        break;
                    }
                    read.takes("]").then_some(())?;
                }
                Some(Open::Object(all, key)) => {
                    all.insert(std::mem::take(key), value);
                    if read.takes(",") {
                        read.blanks();
                        *key = read.key()?;
                        break;
                    }
                    read.takes("}").then_some(())?;
                }
            }
            value = match open.pop()? {
                Open::List(all) => Json::List(all),
                Open::Object(all, _) => Json::Object(all),
            };
        }
    }
}

impl Read<'_> {
    fn rest(&self) -> &str {
        &self.text[self.at..]
    }

    fn blanks(&mut self) {
        let rest = self.rest();
        self.at += rest.len() - rest.trim_start_matches([' ', '\t', '\n', '\r']).len();
    }

    fn next(&mut self) -> Option<char> {
        let letter = self.rest().chars().next()?;
        self.at += letter.len_utf8();
        Some(letter)
    }

    fn takes(&mut self, word: &str) -> bool {
        let is_next = self.rest().starts_with(word);
        self.at += if is_next { word.len() } else { 0 };
        is_next
    }

    /// The name of an entry, up to where its value begins.
    fn key(&mut self) -> Option<String> {
        self.takes("\"").then_some(())?;
        let key = self.words()?;
        self.blanks();
        self.takes(":").then_some(())?;
        self.blanks();
        Some(key)
    }

    /// The rest of a text, once its first quote is read. Half a character is a `U+FFFD`, which no name
    /// and no address may hold either.
    fn words(&mut self) -> Option<String> {
        let mut words = String::new();
        loop {
            words.push(match self.next()? {
                '"' => return Some(words),
                '\\' => match self.next()? {
                    'b' => '\u{8}',
                    'f' => '\u{c}',
                    'n' => '\n',
                    'r' => '\r',
                    't' => '\t',
                    'u' => self.code()?,
                    same @ ('"' | '\\' | '/') => same,
                    _ => return None,
                },
                letter if letter < ' ' => return None,
                letter => letter,
            });
        }
    }

    fn code(&mut self) -> Option<char> {
        let first = self.digits()?;
        if (0xd800..0xdc00).contains(&first) && self.rest().starts_with("\\u") {
            let here = self.at;
            self.at += 2;
            // Four that are no digits are read again as what they are, and refused there.
            if let Some(second @ 0xdc00..0xe000) = self.digits() {
                return char::from_u32(0x10000 + ((first - 0xd800) << 10) + (second - 0xdc00));
            }
            self.at = here;
        }
        Some(char::from_u32(first).unwrap_or('\u{fffd}'))
    }

    fn digits(&mut self) -> Option<u32> {
        let four = self.rest().get(..4)?;
        let is_code = four.bytes().all(|byte| byte.is_ascii_hexdigit());
        let code = u32::from_str_radix(four, 16).ok().filter(|_| is_code)?;
        self.at += 4;
        Some(code)
    }

    /// A number or a word such as `null`, from its first letter on.
    fn other(&mut self, first: char) -> Option<Json> {
        self.at -= first.len_utf8();
        let words = ["null", "true", "false", "NaN", "Infinity", "-Infinity"];
        if words.iter().any(|word| self.takes(word)) {
            return Some(Json::Other);
        }
        self.takes("-");
        let whole = self.count();
        let begins_with_zero = self.text.as_bytes().get(self.at - whole) == Some(&b'0');
        if whole == 0 || (whole > 1 && begins_with_zero) {
            return None;
        }
        let mut is_whole = true;
        let here = self.at;
        if self.takes(".") {
            if self.count() == 0 {
                self.at = here;
                return None;
            }
            is_whole = false;
        }
        if self.takes("e") || self.takes("E") {
            let _ = self.takes("+") || self.takes("-");
            if self.count() == 0 {
                return None;
            }
            is_whole = false;
        }
        (!is_whole || whole <= DIGITS).then_some(Json::Other)
    }

    /// Goes past the digits that are next, and says how many there were.
    fn count(&mut self) -> usize {
        let rest = self.rest();
        let count = rest.bytes().take_while(u8::is_ascii_digit).count();
        self.at += count;
        count
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn what_python_reads_is_read_and_nothing_else() {
        let deep = |count| format!("{}{}", "[".repeat(count), "]".repeat(count));
        let long = "9".repeat(DIGITS);
        for text in [
            " {\"a\" : [1, -0.5e+3, NaN, -Infinity, null], \"a\": {}} \n",
            r#""\ud83d\ude00 \ud800 \ud800\u0041 \/""#,
            &deep(100_000),
            &long,
            &format!("{long}9.0"),
        ] {
            assert!(read(text).is_some(), "{:.40}", text);
        }
        for text in [
            "",
            "[1,]",
            "{\"a\":1,}",
            "{a:1}",
            "[1 2]",
            "01",
            "1.",
            "1.e3",
            "-",
            "+1",
            "1e",
            "\"\t\"",
            r#""\x""#,
            r#""\u12g4""#,
            r#""\ud800\u12""#,
            "\"",
            "[",
            "nul",
            "\u{feff}[]",
            "[]]",
            "\u{a0}1",
            &format!("{long}9"),
            &format!("-{long}9"),
        ] {
            assert!(read(text).is_none(), "{:.40}", text);
        }
        let Some(Json::Text(words)) = read(r#""\ud83d\ude00\ud800\u0041\ud800\ud83d\ude00""#)
        else {
            panic!("no text");
        };
        assert_eq!(words, "😀\u{fffd}A\u{fffd}😀");
        let Some(Json::Object(last)) = read(r#"{"a": 1, "a": "x"}"#) else {
            panic!("no object");
        };
        assert!(matches!(&last["a"], Json::Text(words) if words == "x"));
    }
}
