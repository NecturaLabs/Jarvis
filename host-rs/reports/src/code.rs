//! Colours in a piece of code: its strings, numbers, comments, keywords and calls.
//!
//! One reading serves every language, so it knows little of each. Code it reads wrongly has another
//! colour and never other characters.

use crate::html::Html;

const KEYWORDS: &[&str] = &[
    "abstract",
    "and",
    "as",
    "async",
    "await",
    "break",
    "case",
    "catch",
    "class",
    "const",
    "continue",
    "def",
    "default",
    "defer",
    "del",
    "do",
    "elif",
    "else",
    "elsif",
    "end",
    "enum",
    "except",
    "export",
    "extends",
    "extern",
    "false",
    "finally",
    "fn",
    "for",
    "from",
    "func",
    "function",
    "go",
    "goto",
    "if",
    "impl",
    "implements",
    "import",
    "in",
    "include",
    "interface",
    "is",
    "lambda",
    "let",
    "loop",
    "match",
    "mod",
    "mut",
    "namespace",
    "new",
    "nil",
    "none",
    "not",
    "null",
    "or",
    "package",
    "pass",
    "private",
    "protected",
    "pub",
    "public",
    "raise",
    "return",
    "self",
    "static",
    "struct",
    "super",
    "switch",
    "then",
    "this",
    "throw",
    "trait",
    "true",
    "try",
    "type",
    "union",
    "unsafe",
    "use",
    "using",
    "var",
    "void",
    "where",
    "while",
    "with",
    "yield",
];
const SQL: &[&str] = &[
    "alter",
    "and",
    "as",
    "asc",
    "by",
    "case",
    "count",
    "create",
    "delete",
    "desc",
    "distinct",
    "drop",
    "else",
    "end",
    "exists",
    "from",
    "group",
    "having",
    "in",
    "index",
    "inner",
    "insert",
    "into",
    "is",
    "join",
    "key",
    "left",
    "like",
    "limit",
    "not",
    "null",
    "on",
    "or",
    "order",
    "outer",
    "primary",
    "references",
    "right",
    "select",
    "set",
    "table",
    "then",
    "union",
    "unique",
    "update",
    "values",
    "view",
    "when",
    "where",
    "with",
];

/// What the page calls a language, or what was written for one that is not here.
pub fn name(info: &str) -> &str {
    match &*info.to_ascii_lowercase() {
        "" => "Code",
        "bash" | "sh" | "shell" => "Shell",
        "c" => "C",
        "cpp" | "c++" => "C++",
        "csharp" | "cs" | "c#" => "C#",
        "css" => "CSS",
        "go" => "Go",
        "html" => "HTML",
        "java" => "Java",
        "javascript" | "js" => "JavaScript",
        "json" => "JSON",
        "python" | "py" => "Python",
        "rust" | "rs" => "Rust",
        "sql" => "SQL",
        "text" | "txt" => "Text",
        "toml" => "TOML",
        "typescript" | "ts" => "TypeScript",
        "xml" => "XML",
        "yaml" | "yml" => "YAML",
        _ => info,
    }
}

/// How a language writes comments, and whether the case of its words counts.
struct Ways {
    comments: &'static [(&'static str, &'static str)],
    keywords: &'static [&'static str],
    any_case: bool,
}

fn ways(language: &str) -> Option<Ways> {
    const LINE: &str = "\n";
    let (comments, keywords): (&[_], _) = match language {
        "text" | "txt" | "plain" | "ascii" | "output" | "log" | "mermaid" | "markdown" | "md" => {
            return None;
        }
        "sql" | "sqlite" | "postgres" | "postgresql" | "mysql" => {
            (&[("--", LINE), ("/*", "*/")], SQL)
        }
        "lua" | "haskell" | "hs" => (&[("--", LINE)], KEYWORDS),
        "html" | "xml" | "svg" => (&[("<!--", "-->")], &[]),
        "css" => (&[("/*", "*/")], &[]),
        "json" => (&[], &["true", "false", "null"]),
        "python" | "py" | "sh" | "bash" | "shell" | "zsh" | "fish" | "yaml" | "yml" | "toml"
        | "ruby" | "rb" | "perl" | "r" | "make" | "makefile" | "dockerfile" | "ini" | "conf"
        | "nix" | "elixir" | "powershell" => (&[("#", LINE)], KEYWORDS),
        _ => (&[("//", LINE), ("/*", "*/")], KEYWORDS),
    };
    Some(Ways {
        comments,
        keywords,
        any_case: keywords.len() == SQL.len(),
    })
}

/// Says `code` in colour. An unnamed language stays plain, as a guess would colour prose.
pub fn say(html: &mut Html, language: &str, code: &str) {
    let language = language.to_ascii_lowercase();
    let Some(ways) = (!language.is_empty()).then(|| ways(&language)).flatten() else {
        html.say(code);
        return;
    };
    let mut strings = Strings::default();
    let mut at = 0;
    while let Some(c) = code[at..].chars().next() {
        let (class, length) = piece(code, at, c, &ways, &mut strings);
        let said = &code[at..at + length];
        match class {
            "" => html.say(said),
            _ => html.say_as(class, said),
        }
        at += length;
    }
}

/// What `code` has at `at`, and how many bytes that is.
fn piece(
    code: &str,
    at: usize,
    c: char,
    ways: &Ways,
    strings: &mut Strings,
) -> (&'static str, usize) {
    let rest = &code[at..];
    for (begins, ends) in ways.comments {
        if let Some(inside) = rest.strip_prefix(begins) {
            let closing = if *ends == "\n" { 0 } else { ends.len() };
            let length = inside.find(ends).map_or(inside.len(), |at| at + closing);
            return ("cmt", begins.len() + length);
        }
    }
    if matches!(c, '"' | '\'' | '`') {
        // One that does not close on its line is an apostrophe.
        let length = strings.length(code, at, c);
        return length.map_or(("", c.len_utf8()), |length| ("str", length));
    }
    let of_a_word = |c: char| c.is_alphanumeric() || c == '_';
    if !of_a_word(c) {
        // All that was looked at is taken, so nothing is looked at twice.
        let (one, others) = rest.split_at(c.len_utf8());
        let plain = others
            .find(|c: char| of_a_word(c) || matches!(c, '"' | '\'' | '`' | '/' | '#' | '-' | '<'));
        return ("", one.len() + plain.unwrap_or(others.len()));
    }
    let length = rest.find(|c| !of_a_word(c)).unwrap_or(rest.len());
    let (word, after) = rest.split_at(length);
    let known = |keyword: &str| {
        if ways.any_case {
            keyword.eq_ignore_ascii_case(word)
        } else {
            keyword == word
                || (matches!(word, "True" | "False" | "None") && keyword.eq_ignore_ascii_case(word))
        }
    };
    let class = if c.is_ascii_digit() {
        "num"
    } else if ways.keywords.iter().any(|keyword| known(keyword)) {
        "kw"
    } else if after.starts_with('(') {
        "fn"
    } else if after.starts_with(':') && !after.starts_with("::") {
        "attr"
    } else if c.is_uppercase() && !ways.any_case && !ways.keywords.is_empty() {
        "type"
    } else {
        ""
    };
    (class, length)
}

/// Finds where strings close, and reads no line again and again for that: anybody can send a page here.
#[derive(Default)]
struct Strings {
    /// Up to where no string closes that begins with `"`, `'` or a backtick. A quote before that is an
    /// escaped one of a line that was read to its end, so what comes after it was read as it would be now.
    unclosed: [usize; 3],
    /// How many letters were looked at.
    read: usize,
}

impl Strings {
    /// The bytes of the string at `at`, up to its closing `quote` on the same line.
    fn length(&mut self, code: &str, at: usize, quote: char) -> Option<usize> {
        let unclosed = match quote {
            '"' => &mut self.unclosed[0],
            '\'' => &mut self.unclosed[1],
            _ => &mut self.unclosed[2],
        };
        if at < *unclosed {
            return None;
        }
        let mut escaped = false;
        for (after, c) in code[at..].char_indices().skip(1) {
            self.read += 1;
            match c {
                '\n' => {
                    *unclosed = at + after;
                    return None;
                }
                _ if escaped => escaped = false,
                '\\' => escaped = true,
                _ if c == quote => return Some(after + c.len_utf8()),
                _ => {}
            }
        }
        *unclosed = code.len();
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn no_code_is_read_again_and_again() {
        for piece in ["\\\"", "\\\"\\'\\`", "\"'`", "it's \\\"", "'\\\"\n"] {
            let code = piece.repeat(5000);
            let (mut strings, mut at) = (Strings::default(), 0);
            let ways = ways("python").unwrap();
            while let Some(c) = code[at..].chars().next() {
                at += super::piece(&code, at, c, &ways, &mut strings).1;
            }
            // Once for each kind of quote.
            assert!(
                strings.read <= 3 * code.len(),
                "{piece:?}: {}",
                strings.read
            );
        }
    }

    /// What is looked at for a piece is part of it, so all of a code is looked at once.
    #[test]
    fn code_without_words_is_one_piece() {
        for piece in ["[", "%]", ").", "é[", "\u{1f600} ", "\n", "@&{"] {
            let code = piece.replace('é', "\u{301}").repeat(5000);
            let ways = ways("rust").unwrap();
            let c = code.chars().next().unwrap();
            let (class, length) = super::piece(&code, 0, c, &ways, &mut Strings::default());
            assert_eq!((class, length), ("", code.len()), "{piece:?}");
            let more = code.clone() + "x";
            let (_, length) = super::piece(&more, 0, c, &ways, &mut Strings::default());
            assert_eq!(length, code.len(), "{piece:?}");
        }
    }

    #[test]
    fn a_string_is_found_after_one_that_does_not_close() {
        let colours = |code: &str| {
            let mut html = Html::default();
            say(&mut html, "python", code);
            html.text.matches("\"str\"").count()
        };
        assert_eq!(colours("it's \\\" 'a' \n\"b\" 'c'"), 3);
        assert_eq!(colours(r#"\"a\" b\" c"#), 0);
        assert_eq!(colours(r#"\"a\" b\" c""#), 1);
    }
}
