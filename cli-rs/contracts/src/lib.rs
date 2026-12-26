//! Files from the repository's `contracts/`, built into the client.
//!
//! The server and the web page read the same folder. Most values are read while the client is
//! compiled, so a name that is missing or of the wrong kind is a build error:
//!
//! ```
//! const LIMIT: usize = jarvis_contracts::LIMITS.at("message").at("characters").whole();
//! assert_eq!(LIMIT, 10_000);
//! ```

pub mod artifacts;
pub mod folders;
pub mod words;

/// The thinking efforts, least first, with their labels.
pub const EFFORTS: [(&str, &str); 4] = CHOICES.at("effort").pairs();

/// Whether a word names a thinking effort.
pub fn is_effort(word: &str) -> bool {
    EFFORTS.iter().any(|(effort, _)| *effort == word)
}

/// How large and how long things may be.
pub const LIMITS: Json = Json::new(include_str!("../../../contracts/limits.json"));
/// The values each option may have, in order, most with the label shown.
pub const CHOICES: Json = Json::new(include_str!("../../../contracts/choices.json"));
/// What more than one side says in the same words; `{names}` are filled in.
pub const TEXTS: Json = Json::new(include_str!("../../../contracts/texts.json"));
/// What is taken out of a document, and where people write in one. Read as JSON.
pub const DOCUMENT: &str = include_str!("../../../contracts/document.json");
/// What is masked wherever text is kept or shown, as patterns with look-around.
pub const MASKS: &str = include_str!("../../../contracts/masks.json");
/// The words and shapes long-term memory goes by, the same as on the host.
pub const MEMORY: Json = Json::new(include_str!("../../../contracts/memory.json"));
/// How large a sum may be, and why one is not worked out.
pub const CALCULATOR: Json = Json::new(include_str!("../../../contracts/calculator.json"));
/// How the audit log is written, by the client and by the host.
pub const AUDIT: Json = Json::new(include_str!("../../../contracts/audit.json"));
/// The numbers that name what went wrong.
pub const ERRORS: Json = Json::new(include_str!("../../../contracts/errors.json"));
/// What a line in the logs may hold.
pub const LOGS: Json = Json::new(include_str!("../../../contracts/logs.json"));
/// The web tools, and what may not leave in an address.
pub const WEB: Json = Json::new(include_str!("../../../contracts/web.json"));
/// Which names are keys and logins, and what is said of files. Read as JSON.
pub const FILES: &str = include_str!("../../../contracts/files.json");
/// The slash commands, and what each does in a few words.
pub const COMMANDS: Json = Json::new(include_str!("../../../contracts/commands.json"));
/// The tools the client offers the model: name, description, arguments and what each one does.
pub const CATALOG: &str = include_str!("../../../contracts/catalog.json");
/// What the people in a call may have done with those tools, and what is refused to them.
pub const CALLERS: &str = include_str!("../../../contracts/callers.json");
/// The client's commands, its help text and the settings it knows.
pub const HELP: &str = include_str!("../../../contracts/help.json");
/// What an answer of Jarvis is checked for: its stock openers and offers, and two claims.
pub const REPLIES: &str = include_str!("../../../contracts/replies.json");
/// The pages the web server writes itself, in lines; `{names}` are filled in, once and with safe HTML.
pub const PAGES: &str = include_str!("../../../contracts/pages.json");
/// The rules every request to the model begins with, before what the engine adds.
pub const SYSTEM: &str = include_str!("../../../contracts/guides/system.md");
/// The rules a request of the people in a call begins with, in place of those.
pub const CALLERS_GUIDE: &str = include_str!("../../../contracts/guides/callers.md");
/// The security guide the server ships as a skill, with its front matter.
pub const SECURITY_GUIDE: &str = include_str!("../../../contracts/guides/security-guidance.md");
/// How work in a project is done, one rule a file, for the terminal client and Jarvis Web alike.
pub mod work {
    pub const CLEANUP: &str = include_str!("../../../contracts/prompts/work/cleanup.md");
    pub const DONE: &str = include_str!("../../../contracts/prompts/work/done.md");
    pub const GUIDES: &str = include_str!("../../../contracts/prompts/work/guides.md");
    pub const INTERACTIVE: &str = include_str!("../../../contracts/prompts/work/interactive.md");
    pub const READING: &str = include_str!("../../../contracts/prompts/work/reading.md");
    pub const TESTS: &str = include_str!("../../../contracts/prompts/work/tests.md");
    pub const TIDY: &str = include_str!("../../../contracts/prompts/work/tidy.md");
    pub const TOGETHER: &str = include_str!("../../../contracts/prompts/work/together.md");
}

/// One value in an embedded JSON file. Every method can run at compile time, where a panic is a
/// build error that names the line asking.
#[derive(Clone, Copy)]
pub struct Json {
    text: &'static str,
    at: usize,
}

impl Json {
    pub const fn new(text: &'static str) -> Self {
        Self {
            text,
            at: space(text.as_bytes(), 0),
        }
    }

    /// The value an object holds under `key`.
    pub const fn at(self, key: &str) -> Self {
        let json = self.text.as_bytes();
        assert!(json[self.at] == b'{', "not an object in contracts/");
        let mut at = space(json, self.at + 1);
        while json[at] != b'}' {
            let end = skip(json, at);
            let value = after_colon(json, end);
            if same(json, at + 1, end - 1, key.as_bytes()) {
                return Self {
                    text: self.text,
                    at: value,
                };
            }
            at = next(json, skip(json, value));
        }
        panic!("no such name in contracts/");
    }

    /// The names an object holds, in the file's order. `N` must be how many there are.
    pub const fn names<const N: usize>(self) -> [&'static str; N] {
        let json = self.text.as_bytes();
        assert!(json[self.at] == b'{', "not an object in contracts/");
        let mut names = [""; N];
        let mut at = space(json, self.at + 1);
        let mut found = 0;
        while json[at] != b'}' {
            assert!(found < N, "more names in contracts/ than asked for");
            names[found] = Self {
                text: self.text,
                at,
            }
            .words();
            found += 1;
            at = next(json, skip(json, after_colon(json, skip(json, at))));
        }
        assert!(found == N, "fewer names in contracts/ than asked for");
        names
    }

    /// The strings a list holds. `N` must be how many there are.
    pub const fn list<const N: usize>(self) -> [&'static str; N] {
        let json = self.text.as_bytes();
        assert!(json[self.at] == b'[', "not a list in contracts/");
        let mut items = [""; N];
        let mut at = space(json, self.at + 1);
        let mut found = 0;
        while json[at] != b']' {
            assert!(found < N, "more items in contracts/ than asked for");
            items[found] = Self {
                text: self.text,
                at,
            }
            .words();
            found += 1;
            at = next(json, skip(json, at));
        }
        assert!(found == N, "fewer items in contracts/ than asked for");
        items
    }

    /// The names of an object of strings with the string each holds, in the file's order.
    pub const fn pairs<const N: usize>(self) -> [(&'static str, &'static str); N] {
        let names: [&'static str; N] = self.names();
        let mut pairs = [("", ""); N];
        let mut at = 0;
        while at < N {
            pairs[at] = (names[at], self.at(names[at]).words());
            at += 1;
        }
        pairs
    }

    /// A string without escapes.
    pub const fn words(self) -> &'static str {
        let json = self.text.as_bytes();
        assert!(json[self.at] == b'"', "not text in contracts/");
        let end = skip(json, self.at) - 1;
        let mut at = self.at + 1;
        while at < end {
            assert!(json[at] != b'\\', "escaped text in contracts/");
            at += 1;
        }
        self.text.split_at(end).0.split_at(self.at + 1).1
    }

    /// A whole number of zero or more.
    pub const fn whole(self) -> usize {
        let (value, places) = self.digits();
        assert!(places == 0, "not a whole number in contracts/");
        value as usize
    }

    /// A whole number, negative or not.
    pub const fn code(self) -> i32 {
        let negative = self.text.as_bytes()[self.at] == b'-';
        let start = Self {
            text: self.text,
            at: self.at + negative as usize,
        };
        let value = start.whole() as i32;
        if negative { -value } else { value }
    }

    /// A number of zero or more, with or without a fraction.
    pub const fn number(self) -> f64 {
        let (value, places) = self.digits();
        let mut scale = 1u64;
        let mut place = 0;
        while place < places {
            scale *= 10;
            place += 1;
        }
        value as f64 / scale as f64
    }

    /// The digits of a number without its point, and how many of them follow the point.
    const fn digits(self) -> (u64, u32) {
        let json = self.text.as_bytes();
        let (mut value, mut places, mut point) = (0u64, 0, false);
        let mut at = self.at;
        assert!(json[at].is_ascii_digit(), "not a number in contracts/");
        while json[at].is_ascii_digit() || json[at] == b'.' {
            if json[at] == b'.' {
                point = true;
            } else {
                value = value * 10 + (json[at] - b'0') as u64;
                places += point as u32;
            }
            at += 1;
        }
        assert!(
            !matches!(json[at], b'e' | b'E'),
            "write the number out in contracts/"
        );
        (value, places)
    }
}

const fn same(json: &[u8], start: usize, end: usize, key: &[u8]) -> bool {
    if end - start != key.len() {
        return false;
    }
    let mut at = 0;
    while at < key.len() {
        if json[start + at] != key[at] {
            return false;
        }
        at += 1;
    }
    true
}

const fn space(json: &[u8], mut at: usize) -> usize {
    while json[at].is_ascii_whitespace() {
        at += 1;
    }
    at
}

const fn after_colon(json: &[u8], at: usize) -> usize {
    let at = space(json, at);
    assert!(json[at] == b':', "invalid JSON in contracts/");
    space(json, at + 1)
}

/// The next entry after a value: past a comma, or at the closing bracket.
const fn next(json: &[u8], at: usize) -> usize {
    let at = space(json, at);
    if json[at] == b',' {
        space(json, at + 1)
    } else {
        at
    }
}

/// The first byte after the value that starts at `at`.
const fn skip(json: &[u8], mut at: usize) -> usize {
    let mut depth = 0;
    loop {
        match json[at] {
            b'"' => {
                at += 1;
                while json[at] != b'"' {
                    at += 1 + (json[at] == b'\\') as usize;
                }
                at += 1;
            }
            b'{' | b'[' => {
                depth += 1;
                at += 1;
            }
            b'}' | b']' => {
                depth -= 1;
                at += 1;
            }
            _ => {
                while !matches!(
                    json[at],
                    b'"' | b'{' | b'[' | b'}' | b']' | b',' | b':' | b' ' | b'\n'
                ) {
                    at += 1;
                }
                // Punctuation between the values of an object or a list.
                if depth > 0 && matches!(json[at], b',' | b':' | b' ' | b'\n') {
                    at += 1;
                }
            }
        }
        if depth == 0 {
            return at;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE: Json = Json::new(
        r#" {"a": {"b, \"}": [1, {"c": "]"}], "size": 12, "part": 0.125, "words": "Plain — text."},
            "list": {"none": {"label": "Off"}, "low": 1}, "last": 3, "below": -12,
            "rest": ["x", "y"], "plain": {"k": "v"} }"#,
    );

    #[test]
    fn values_are_read_through_nested_and_escaped_ones() {
        const SIZE: usize = SAMPLE.at("a").at("size").whole();
        const WORDS: &str = SAMPLE.at("a").at("words").words();
        assert_eq!((SIZE, WORDS), (12, "Plain — text."));
        assert_eq!(SAMPLE.at("a").at("part").number(), 0.125);
        assert_eq!(SAMPLE.at("last").whole(), 3);
        assert_eq!(
            (SAMPLE.at("last").code(), SAMPLE.at("below").code()),
            (3, -12)
        );
        assert_eq!(SAMPLE.at("list").names(), ["none", "low"]);
        assert_eq!(SAMPLE.at("list").at("none").at("label").words(), "Off");
        assert_eq!(SAMPLE.at("rest").list(), ["x", "y"]);
        assert_eq!(SAMPLE.at("plain").pairs(), [("k", "v")]);
    }

    #[test]
    #[should_panic(expected = "no such name")]
    fn a_name_inside_another_value_is_not_found() {
        SAMPLE.at("size");
    }

    #[test]
    #[should_panic(expected = "fewer names")]
    fn a_list_that_shrank_is_noticed() {
        SAMPLE.at("list").names::<3>();
    }

    #[test]
    #[should_panic(expected = "not a whole number")]
    fn a_fraction_is_not_a_size() {
        SAMPLE.at("a").at("part").whole();
    }
}
