//! Markdown as safe HTML: headings, flat lists, tables, code and what may be in a line.
//! `contracts/cases/artifact_page.json` has what becomes of a text.

use std::sync::LazyLock;

use fancy_regex::Regex;

use super::escaped;
use crate::words::{is_space, strip};

/// What ends a line for Python.
const LINE_ENDS: [char; 10] = [
    '\n', '\r', '\u{b}', '\u{c}', '\u{1c}', '\u{1d}', '\u{1e}', '\u{85}', '\u{2028}', '\u{2029}',
];

fn lines(words: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut rest = words;
    while let Some(end) = rest.find(LINE_ENDS) {
        lines.push(&rest[..end]);
        rest = &rest[end..];
        let ending = if rest.starts_with("\r\n") {
            2
        } else {
            rest.chars().next().map_or(0, char::len_utf8)
        };
        rest = &rest[ending..];
    }
    if !rest.is_empty() {
        lines.push(rest);
    }
    lines
}

/// Words between two marks as an element of their own: no mark, and no letter of one, is in them.
fn with_marked(words: &str, mark: &str, tag: &str) -> String {
    let mut kept = String::with_capacity(words.len());
    let (mut done, mut at) = (0, 0);
    while let Some(begin) = words[at..].find(mark).map(|found| at + found) {
        let inner = begin + mark.len();
        let Some(end) = words[inner..].find(&mark[..1]).map(|found| inner + found) else {
            break;
        };
        at = end;
        if end == inner {
            at = begin + 1;
        } else if words[end..].starts_with(mark) {
            kept.push_str(&words[done..begin]);
            kept.push_str(&format!("<{tag}>{}</{tag}>", &words[inner..end]));
            done = end + mark.len();
            at = done;
        }
    }
    kept.push_str(&words[done..]);
    kept
}

/// Stars between two digits, as in `2*3` and `2**3`: they are a sum, and stay as they are.
fn with_sums(words: &str) -> String {
    let mut kept = String::with_capacity(words.len());
    let mut rest = words;
    let mut before = false;
    while let Some(letter) = rest.chars().next() {
        let stars = if before && letter == '*' {
            rest.len() - rest.trim_start_matches('*').len()
        } else {
            0
        };
        let after = rest[stars..].chars().next();
        if (1..=2).contains(&stars) && after.is_some_and(|after| after.is_ascii_digit()) {
            kept.push_str(&"&#42;".repeat(stars));
            rest = &rest[stars..];
            before = false;
        } else {
            kept.push(letter);
            rest = &rest[letter.len_utf8()..];
            before = letter.is_ascii_digit();
        }
    }
    kept
}

/// Words between two stars that stand alone.
fn with_emphasis(words: &str) -> String {
    let mut kept = String::with_capacity(words.len());
    let mut at = 0;
    while let Some(begin) = words[at..].find('*').map(|found| at + found) {
        kept.push_str(&words[at..begin]);
        let inner = &words[begin + 1..];
        let end = inner.find('*').filter(|end| *end > 0);
        let stands_alone = !words[..begin].ends_with('*')
            && end.is_some_and(|end| !inner[end + 1..].starts_with('*'));
        if let Some(end) = end.filter(|_| stands_alone) {
            kept.push_str("<em>");
            kept.push_str(&inner[..end]);
            kept.push_str("</em>");
            at = begin + 1 + end + 1;
        } else {
            kept.push('*');
            at = begin + 1;
        }
    }
    kept.push_str(&words[at..]);
    kept
}

/// The address of a link at the start of `words`, up to its `)`.
fn address(words: &str) -> Option<&str> {
    const LONGEST: usize = 2048;
    let after = ["https://", "http://"].map(|begin| words.strip_prefix(begin));
    let after = after.into_iter().flatten().next()?;
    let is_end = |(_, letter): &(usize, char)| *letter == ')' || is_space(*letter);
    let (length, end) = after.char_indices().take(LONGEST + 1).find(is_end)?;
    (length > 0 && end == ')').then(|| &words[..words.len() - after.len() + length])
}

/// Links, each from the bracket next to its words on.
fn with_links(words: &str) -> String {
    let mut kept = String::with_capacity(words.len());
    let mut done = 0;
    let mut begin = None;
    let mut at = 0;
    while let Some(bracket) = words[at..].find(['[', ']']).map(|found| at + found) {
        at = bracket + 1;
        if words[bracket..].starts_with('[') {
            begin = Some(bracket);
            continue;
        }
        let Some(begin) = begin.take().filter(|begin| begin + 1 < bracket) else {
            continue;
        };
        let Some(address) = words[at..].strip_prefix('(').and_then(address) else {
            continue;
        };
        kept.push_str(&words[done..begin]);
        let name = &words[begin + 1..bracket];
        kept.push_str(&format!(
            "<a href=\"{address}\" rel=\"noopener noreferrer\">{name}</a>"
        ));
        done = at + address.len() + 2;
        at = done;
    }
    kept.push_str(&words[done..]);
    kept
}

/// What may be in a line, once the line is escaped.
fn inline(raw: &str) -> String {
    let words = with_marked(&escaped(raw), "`", "code");
    let words = with_marked(&with_sums(&words), "**", "strong");
    with_links(&with_emphasis(&words))
}

/// The value of a digit of any script: each has its ten in a row, from the zero on.
fn digit(letter: char) -> Option<u32> {
    static DIGIT: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r"\A\d\z").ok());
    if letter.is_ascii() {
        return letter.to_digit(10);
    }
    let is_one = |code: u32| {
        let letter = char::from_u32(code).unwrap_or_default();
        let is_one = |pattern: &Regex| pattern.is_match(letter.encode_utf8(&mut [0; 4]));
        DIGIT
            .as_ref()
            .is_some_and(|digit| is_one(digit).unwrap_or(false))
    };
    let code = u32::from(letter);
    if !is_one(code) {
        return None;
    }
    let before = (1..).take_while(|less| is_one(code - less)).count();
    u32::try_from(before % 10).ok()
}

/// The number of an item, `None` for one with a mark, and its words.
fn item(line: &str) -> Option<(Option<u32>, &str)> {
    const LONGEST: usize = 9;
    let (number, rest) = if let Some(rest) = line.strip_prefix(['-', '+', '*']) {
        (None, rest)
    } else {
        let digits: Vec<u32> = line.chars().map_while(digit).take(LONGEST + 1).collect();
        if !(1..=LONGEST).contains(&digits.len()) {
            return None;
        }
        let length: usize = line.chars().take(digits.len()).map(char::len_utf8).sum();
        let number = digits.iter().fold(0, |number, digit| number * 10 + digit);
        (Some(number), line[length..].strip_prefix(['.', ')'])?)
    };
    let words = rest.trim_start_matches(is_space);
    (words.len() < rest.len()).then_some((number, words))
}

fn heading(line: &str) -> Option<(usize, &str)> {
    let rest = line.trim_start_matches('#');
    let level = line.len() - rest.len();
    let words = rest.trim_start_matches(is_space);
    ((1..=6).contains(&level) && words.len() < rest.len()).then_some((level, words))
}

/// The cells of a line, cut at each `|` without a `\` before it.
fn cells(line: &str) -> Vec<String> {
    let line = line.strip_prefix('|').unwrap_or(line);
    let mut cells = Vec::new();
    let mut begin = 0;
    for (at, _) in line.match_indices('|') {
        if !line[..at].ends_with('\\') {
            cells.push(&line[begin..at]);
            begin = at + 1;
        }
    }
    let last = &line[begin..];
    if !strip(last).is_empty() {
        cells.push(last);
    }
    cells
        .into_iter()
        .map(|cell| strip(cell).replace(r"\|", "|"))
        .collect()
}

fn has_cells(line: &str) -> bool {
    let mut marks = line.match_indices('|');
    marks.any(|(at, _)| !line[..at].ends_with('\\'))
}

/// Where the text of a column stands, by its line below the headings, or `None` when it is no such
/// line.
fn alignment(cell: &str) -> Option<&'static str> {
    let inner = cell.strip_prefix(':').unwrap_or(cell);
    let inner = inner.strip_suffix(':').unwrap_or(inner);
    if inner.is_empty() || !inner.bytes().all(|byte| byte == b'-') {
        return None;
    }
    Some(match (cell.starts_with(':'), cell.ends_with(':')) {
        (true, true) => "center",
        (true, false) => "start",
        (false, true) => "end",
        (false, false) => "",
    })
}

/// A row has the cells written in it and no more: filled up to the headings, a few lines would make
/// a page of many times their size.
fn row(cells: &[String], columns: &[&str], is_header: bool) -> String {
    let (tag, scope) = if is_header {
        ("th", " scope=\"col\"")
    } else {
        ("td", "")
    };
    let mut row = "<tr>".to_owned();
    for (cell, column) in cells.iter().zip(columns) {
        let words = inline(cell);
        let class = match *column {
            "" => String::new(),
            column => format!(" class=\"text-{column}\""),
        };
        row.push_str(&format!("<{tag}{scope}{class}>{words}</{tag}>"));
    }
    row + "</tr>"
}

/// Writes the table that begins with `line`, and returns how many of the lines after it are its
/// own. `None` when there is no table.
fn table(line: &str, after: &[&str], out: &mut Vec<String>) -> Option<usize> {
    if !has_cells(line) {
        return None;
    }
    let headers = cells(line);
    let columns = cells(strip(after.first()?));
    let columns: Vec<_> = columns
        .iter()
        .map(|cell| alignment(cell))
        .collect::<Option<_>>()?;
    if columns.is_empty() || columns.len() != headers.len() {
        return None;
    }
    out.push("<div class=\"artifact-table\"><table>".to_owned());
    out.push("<thead>".to_owned());
    out.push(row(&headers, &columns, true));
    out.push("</thead><tbody>".to_owned());
    let is_row = |line: &&str| {
        has_cells(line)
            && !line.starts_with('#')
            && !line.starts_with("```")
            && item(line).is_none()
    };
    let rows = after[1..].iter().map(|line| strip(line)).take_while(is_row);
    let before = out.len();
    out.extend(rows.map(|line| row(&cells(line), &columns, false)));
    let taken = 1 + out.len() - before;
    out.push("</tbody></table></div>".to_owned());
    Some(taken)
}

pub fn html(words: &str) -> String {
    let lines = lines(words);
    let mut out = Vec::new();
    let mut at = 0;
    let mut list = "";
    while let Some(line) = lines.get(at) {
        let line = strip(line);
        at += 1;
        if let Some((number, words)) = item(line) {
            let kind = if number.is_some() { "ol" } else { "ul" };
            if kind != list {
                if !list.is_empty() {
                    out.push(format!("</{list}>"));
                }
                out.push(match number {
                    Some(number) if number != 1 => format!("<ol start=\"{number}\">"),
                    _ => format!("<{kind}>"),
                });
                list = kind;
            }
            out.push(format!("<li>{}</li>", inline(words)));
            continue;
        }
        if !list.is_empty() {
            out.push(format!("</{list}>"));
            list = "";
        }
        if line.is_empty() {
            continue;
        }
        if line.starts_with("```") {
            let after = &lines[at..];
            let is_end = |line: &&str| strip(line).starts_with("```");
            let end = after.iter().position(is_end).unwrap_or(after.len());
            let code = after[..end].join("\n");
            out.push(format!("<pre><code>{}</code></pre>", escaped(&code)));
            at += end + 1;
        } else if let Some((level, words)) = heading(line) {
            let level = (level + 1).min(6);
            out.push(format!("<h{level}>{}</h{level}>", inline(words)));
        } else if let Some(taken) = table(line, &lines[at..], &mut out) {
            at += taken;
        } else {
            out.push(format!("<p>{}</p>", inline(line)));
        }
    }
    if !list.is_empty() {
        out.push(format!("</{list}>"));
    }
    out.join("\n")
}

#[cfg(test)]
mod tests {
    use std::time::Instant;

    use serde_json::Value;

    use super::*;

    #[test]
    fn stars_mean_what_they_do_in_the_client_and_on_the_page() {
        let cases = include_str!("../../../../contracts/cases/words.json");
        let cases: Value = serde_json::from_str(cases).unwrap();
        for case in cases["stars"].as_array().unwrap() {
            let page = html(case[0].as_str().unwrap());
            let page = page
                .replace("&lt;", "<")
                .replace("&gt;", ">")
                .replace("&quot;", "\"");
            let page = page.replace("&#x27;", "'").replace("&#42;", "*");
            let page = page.replace("&amp;", "&");
            let shown = case[1].as_str().unwrap();
            assert_eq!(page.trim(), format!("<p>{shown}</p>"), "{case}");
        }
    }

    #[test]
    fn a_text_becomes_the_page_that_python_makes() {
        let cases = include_str!("../../../../contracts/cases/artifact_page.json");
        let cases: Vec<[Value; 2]> = serde_json::from_str(cases).unwrap();
        assert!(cases.len() > 20);
        for [words, page] in cases {
            assert_eq!(html(words.as_str().unwrap()), page, "{words}");
        }
    }

    /// Texts that a page could grow from, or stand still at.
    const PARTS: [&str; 33] = [
        "[a](",
        "&",
        "1. a\n",
        "[a](b)*c*`d`",
        "~~a",
        "[see [a](https://a.example)",
        "[",
        "*",
        "**a",
        "`",
        "[a](http://",
        "[a](https://a.example)",
        "1*",
        "|",
        "[a]",
        "a*b ",
        "\"",
        "\\|",
        "||",
        "|a",
        "|:-:",
        "|-",
        ":-:|",
        "- a\n1. a\n",
        "- a\n",
        "9) ",
        "# a\n",
        "```\n",
        "> ",
        "\n",
        "|\n",
        "|a\n|:-:\n\n",
        "\u{661}. a\n",
    ];

    /// Holds a text to a page of at most 40 times its size, about what a line of `|` alone makes.
    fn grows_no_faster(words: &str) {
        let page = html(words);
        let start: String = words.chars().take(60).collect();
        assert!(
            page.len() <= 40 * words.len() + 200,
            "{} of {start:?}",
            page.len()
        );
    }

    #[test]
    fn a_page_grows_with_its_text_alone() {
        for (columns, rows) in [(1024, 2048), (4, 100), (1, 5000)] {
            for row in ["|\n", "||\n", "a|\n"] {
                let head = format!("{}\n{}\n", "|a".repeat(columns), "|:-:".repeat(columns));
                grows_no_faster(&(head + &row.repeat(rows)));
            }
        }
        for first in PARTS {
            grows_no_faster(&first.repeat(500));
            for second in PARTS {
                grows_no_faster(&format!("{first}{second}").repeat(100));
                grows_no_faster(&(first.repeat(100) + "\n" + &second.repeat(100)));
            }
        }
        // The same texts on every run: a small generator with a fixed start.
        let mut state = 8_u32;
        for _ in 0..500 {
            let mut words = String::new();
            for _ in 0..200 {
                state = state.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
                words.push_str(PARTS[(state >> 16) as usize % PARTS.len()]);
            }
            grows_no_faster(&words);
        }
    }

    #[test]
    fn no_text_takes_long() {
        let began = Instant::now();
        for part in PARTS {
            html(&part.repeat(262_144 / part.len()));
        }
        assert!(began.elapsed().as_secs() < 20, "{:?}", began.elapsed());
    }

    /// Eight times the largest text: it takes 64 times as long where time grows with the square.
    #[test]
    fn time_grows_with_the_text_alone() {
        for part in ["**a", "`a", "*a", "[a", "[a](b)*c*`d`"] {
            let began = Instant::now();
            html(&part.repeat(8 * 262_144 / part.len()));
            assert!(
                began.elapsed().as_secs() < 8,
                "{part} {:?}",
                began.elapsed()
            );
        }
    }
}
