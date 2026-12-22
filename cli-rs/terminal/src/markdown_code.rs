//! Lightweight line highlighting. Unrecognized fences stay literal.
use super::{Ink, Row, Span, cells, diff_ink};
use regex::Regex;
use std::{ops::Range, sync::LazyLock};
use unicode_segmentation::UnicodeSegmentation;

pub(crate) fn highlight(line: &str, language: &str) -> Row {
    let hash_comments = match language {
        "patch" | "diff" => return Row::new(line, diff_ink(line)),
        "py" | "python" | "sh" | "bash" | "zsh" | "toml" | "yaml" | "yml" => true,
        "rust" | "rs" | "js" | "javascript" | "ts" | "typescript" | "tsx" | "jsx" | "mjs"
        | "json" | "c" | "cpp" | "go" | "java" => false,
        _ => return Row::new(line, Ink::Plain),
    };
    static TOKENS: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
        r#""(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|//|#|\b(?:0x[\da-fA-F_]+|\d[\d_]*(?:\.\d+)?)\b|\b\w+\b"#
    ).unwrap()
    });
    let mut row = Row::default();
    let mut pos = 0;
    for token in TOKENS.find_iter(line) {
        let text = token.as_str();
        if (hash_comments && text == "#") || (!hash_comments && text == "//") {
            row.push(&line[pos..token.start()], Ink::Plain);
            row.push(&line[token.start()..], Ink::Muted);
            return row;
        }
        let ink = match text {
            "as" | "async" | "await" | "break" | "class" | "const" | "continue" | "def" | "do"
            | "done" | "elif" | "else" | "enum" | "export" | "except" | "fi" | "fn" | "for"
            | "from" | "func" | "function" | "if" | "impl" | "import" | "in" | "let" | "match"
            | "mod" | "mut" | "pub" | "return" | "self" | "static" | "struct" | "then"
            | "throw" | "trait" | "try" | "type" | "use" | "var" | "while" | "with" | "yield" => {
                Ink::Pink
            }
            "true" | "false" | "True" | "False" | "null" | "None" => Ink::Cyan,
            _ if text.starts_with(['\'', '"']) => Ink::Good,
            _ if text.as_bytes()[0].is_ascii_digit() => Ink::Code,
            _ => continue,
        };
        row.push(&line[pos..token.start()], Ink::Plain);
        row.push(text, ink);
        pos = token.end();
    }
    row.push(&line[pos..], Ink::Plain);
    row
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(in super::super) struct CodeSelection {
    indent: usize,
    source: String,
}

impl CodeSelection {
    pub(in super::super) fn select(&self, columns: Range<usize>) -> String {
        let mut x = self.indent;
        self.source
            .graphemes(true)
            .filter(|g| {
                let start = x;
                x += cells(display(g));
                start < columns.end && x > columns.start
            })
            .collect()
    }
}

fn display(g: &str) -> &str {
    if g == "\t" { "    " } else { g }
}

pub(super) fn wrap(
    rows: &mut Vec<Row>,
    spans: &[Span],
    width: usize,
    mut head: Row,
    mut next: Row,
) {
    if next.width + 4 <= width {
        next.push("↪ ", Ink::Muted);
    }
    let text: String = spans.iter().map(|s| s.text.as_str()).collect();
    let mut pos = 0;
    let mut style = spans.iter();
    let mut span = style.next();
    let mut end = span.map_or(0, |s| s.text.len());
    let start = head.start;
    loop {
        let mut limit = pos;
        let mut boundary = pos;
        let mut room = width - head.width;
        let mut nonblank = false;
        for g in text[pos..].graphemes(true) {
            let Some(left) = room.checked_sub(cells(display(g))) else {
                if boundary > pos {
                    limit = boundary;
                } else if limit == pos {
                    limit += g.len();
                } else if g.starts_with([',', ';', ')', ']', '}']) {
                    let last = text[pos..limit].graphemes(true).next_back().unwrap();
                    if last.len() < limit - pos {
                        limit -= last.len();
                    }
                }
                break;
            };
            room = left;
            limit += g.len();
            nonblank |= !g.trim().is_empty();
            if nonblank && g.starts_with([',', ';', ' ', '\t']) {
                boundary = limit;
            }
        }
        head.code = Some(Box::new(CodeSelection {
            indent: head.width,
            source: text[pos..limit].into(),
        }));
        head.start = start + pos;
        head.code_continuation = pos > 0;
        for (offset, g) in text[pos..limit].grapheme_indices(true) {
            while pos + offset >= end {
                span = style.next();
                end += span.unwrap().text.len();
            }
            let value = display(g);
            head.push(
                if cells(value) <= width - head.width {
                    value
                } else {
                    "�"
                },
                span.unwrap().ink,
            );
        }
        rows.push(head);
        if limit == text.len() {
            break;
        }
        pos = limit;
        head = next.clone();
    }
}
