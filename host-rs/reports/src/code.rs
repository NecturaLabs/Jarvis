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
    let mut rest = code;
    while let Some(c) = rest.chars().next() {
        let (class, length) = piece(rest, c, &ways);
        let (said, after) = rest.split_at(length);
        match class {
            "" => html.say(said),
            _ => html.say_as(class, said),
        }
        rest = after;
    }
}

/// What `rest` begins with, and how many bytes it has.
fn piece(rest: &str, c: char, ways: &Ways) -> (&'static str, usize) {
    for (begins, ends) in ways.comments {
        if let Some(inside) = rest.strip_prefix(begins) {
            let closing = if *ends == "\n" { 0 } else { ends.len() };
            let length = inside.find(ends).map_or(inside.len(), |at| at + closing);
            return ("cmt", begins.len() + length);
        }
    }
    if matches!(c, '"' | '\'' | '`') {
        // One that does not close on its line is an apostrophe.
        return text(rest, c).map_or(("", c.len_utf8()), |length| ("str", length));
    }
    let of_a_word = |c: char| c.is_alphanumeric() || c == '_';
    if !of_a_word(c) {
        let plain = rest
            .find(|c: char| of_a_word(c) || matches!(c, '"' | '\'' | '`' | '/' | '#' | '-' | '<'));
        return ("", plain.filter(|&at| at > 0).unwrap_or(c.len_utf8()));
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

/// The bytes of a string that `rest` begins with, up to its closing `quote` on the same line.
fn text(rest: &str, quote: char) -> Option<usize> {
    let mut escaped = false;
    for (at, c) in rest.char_indices().skip(1) {
        match c {
            '\n' => return None,
            _ if escaped => escaped = false,
            '\\' => escaped = true,
            _ if c == quote => return Some(at + c.len_utf8()),
            _ => {}
        }
    }
    None
}
