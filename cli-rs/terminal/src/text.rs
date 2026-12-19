//! Terminal data stays separate from the control sequences emitted by the driver.
use regex::Regex;
use std::{
    ops::Range,
    sync::{Arc, LazyLock},
};
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;
use url::Url;

pub(crate) fn clean(s: &str) -> String {
    static ESCAPE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
        r"(?s)\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[PX^_].*?\x1b\\|[@-Z\\-_])"
    ).unwrap()
    });
    let s = ESCAPE.replace_all(s, "");
    s.chars().filter(|&c| matches!(c,'\n'|'\t') ||
        (!c.is_control() && !matches!(c, '\u{061c}'|'\u{200b}'|'\u{200e}'|'\u{200f}'|'\u{2028}'..='\u{202e}'|'\u{2060}'..='\u{206f}'|'\u{feff}'))).collect()
}

pub(crate) fn credential(s: &str) -> bool {
    static SUDO: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?:^|[|;&\n])\s*!?\s*(?:[^\s|;&]*/)?sudo(?:\s|$)([^\n|;&]*)").unwrap()
    });
    static PASSWORD_OPTION: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?:^|\s)(?:--stdin\b|-[a-zA-Z]*S)").unwrap());
    static ENV_ASSIGN: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^[A-Za-z_][A-Za-z_0-9]*=").unwrap());
    const SHORT_VALUE: &[u8] = b"aCDghpRrtTUu";
    const LONG_VALUE: &[&str] = &[
        "--auth-type",
        "--chdir",
        "--chroot",
        "--close-from",
        "--command-timeout",
        "--group",
        "--host",
        "--other-user",
        "--prompt",
        "--role",
        "--type",
        "--user",
    ];
    fn split_posix(input: &str) -> Option<Vec<String>> {
        let mut words = Vec::new();
        let mut buf = String::new();
        let mut started = false;
        let mut quote: Option<char> = None;
        for ch in input.chars() {
            if let Some(q) = quote {
                if ch == q {
                    quote = None;
                } else {
                    buf.push(ch);
                }
                continue;
            }
            if matches!(ch, '\'' | '"') {
                quote = Some(ch);
                started = true;
                continue;
            }
            if ch.is_whitespace() {
                if started {
                    words.push(std::mem::take(&mut buf));
                    started = false;
                }
                continue;
            }
            started = true;
            buf.push(ch);
        }
        if quote.is_some() {
            return None;
        }
        if started {
            words.push(buf);
        }
        Some(words)
    }
    fn sudo_stdin(args: &str) -> bool {
        if args
            .chars()
            .any(|c| matches!(c, '$' | '`' | '<' | '>' | '(' | ')' | '\\'))
        {
            return PASSWORD_OPTION.is_match(args);
        }
        let Some(words) = split_posix(args) else {
            return PASSWORD_OPTION.is_match(args);
        };
        let mut iter = words.into_iter();
        while let Some(word) = iter.next() {
            if ENV_ASSIGN.is_match(&word) {
                continue;
            }
            if !word.starts_with('-') || matches!(word.as_str(), "-" | "--") {
                break;
            }
            if word.starts_with("--") {
                let (name, has_eq) = match word.split_once('=') {
                    Some((n, _)) => (n, true),
                    None => (word.as_str(), false),
                };
                if name == "--stdin" {
                    return true;
                }
                if LONG_VALUE.contains(&name) && !has_eq {
                    let _ = iter.next();
                }
                continue;
            }
            for (index, &flag) in word.as_bytes()[1..].iter().enumerate() {
                if flag == b'S' {
                    return true;
                }
                if SHORT_VALUE.contains(&flag) {
                    if index == word.len() - 2 {
                        let _ = iter.next();
                    }
                    break;
                }
            }
        }
        false
    }
    SUDO.captures_iter(s)
        .any(|c| c.get(1).is_some_and(|m| sudo_stdin(m.as_str())))
}

pub(crate) fn masked(s: &str) -> String {
    static SECRETS: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(concat!(
            r"(?s)-----BEGIN[A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END[A-Z0-9 ]*PRIVATE KEY-----|\z)",
            r"|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}",
            r"|xox[abprs]-[A-Za-z0-9-]{10,}|A[KS]IA[0-9A-Z]{16}",
            r"|eyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]{8,}|(?i:\bbearer\s+[\w.~+/-]{16,}=*)",
            r"|(?i:\b[a-z][a-z0-9+.-]*://[^\s:/@]+:[^\s/@]+@)"
        ))
        .unwrap()
    });
    let s = clean(s);
    if credential(&s) {
        return "[redacted]".into();
    }
    SECRETS.replace_all(&s, "[redacted]").into_owned()
}

pub(crate) fn cells(s: &str) -> usize {
    UnicodeWidthStr::width(s)
}

pub(crate) fn fit(s: &str, width: usize) -> String {
    let s = clean(s).replace(['\n', '\t'], " ");
    if width == 0 {
        return String::new();
    }
    if cells(&s) <= width {
        return s;
    }
    let mut left = width - 1;
    let mut out = String::new();
    for g in s.graphemes(true) {
        let Some(n) = left.checked_sub(cells(g)) else {
            break;
        };
        out.push_str(g);
        left = n;
    }
    out.push('…');
    out
}

#[derive(Default, Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Ink {
    #[default]
    Plain,
    Muted,
    Bold,
    Cyan,
    Active,
    Pink,
    Rule,
    Good,
    Warn,
    Error,
    Code,
    Link,
    Selected,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Span {
    pub text: String,
    pub ink: Ink,
    pub link: Option<Arc<str>>,
}

#[derive(Default, Clone, Debug, PartialEq, Eq)]
pub(crate) struct Row {
    pub spans: Vec<Span>,
    pub width: usize,
    pub question: bool,
    // Byte offset in the unwrapped text, excluding the marker.
    pub start: usize,
}
impl Row {
    pub fn new(text: &str, ink: Ink) -> Self {
        let mut row = Self::default();
        row.push(text, ink);
        row
    }
    pub fn text(&self) -> String {
        self.spans.iter().map(|s| s.text.as_str()).collect()
    }
    pub fn push(&mut self, s: &str, ink: Ink) {
        self.part(s, ink, None);
    }
    pub fn part(&mut self, s: &str, ink: Ink, link: Option<Arc<str>>) {
        if s.is_empty() {
            return;
        }
        self.width += cells(s);
        if let Some(last) = self.spans.last_mut()
            && last.ink == ink
            && last.link == link
        {
            last.text.push_str(s);
        } else {
            self.spans.push(Span {
                text: s.to_owned(),
                ink,
                link,
            });
        }
    }
    pub fn link(&self, x: usize) -> Option<Arc<str>> {
        let mut end = 0;
        self.spans
            .iter()
            .find(|span| {
                end += cells(&span.text);
                x < end
            })
            .and_then(|span| span.link.clone())
    }
    pub fn select(&mut self, columns: Range<usize>) -> String {
        let mut selected = String::new();
        let mut x = 0;
        self.width = 0;
        for span in std::mem::take(&mut self.spans) {
            for g in span.text.graphemes(true) {
                let to = x + cells(g);
                let ink = if x < columns.end && to > columns.start {
                    selected.push_str(g);
                    Ink::Selected
                } else {
                    span.ink
                };
                self.part(g, ink, span.link.clone());
                x = to;
            }
        }
        selected.trim_end().into()
    }

    // Wrapping works in terminal cells. Keep links intact when a single word spans rows.
    pub fn wrap(&self, width: usize, prefix: &str, ink: Ink) -> Vec<Row> {
        let width = width.max(1);
        let indent = if cells(prefix) < width {
            cells(prefix)
        } else {
            0
        };
        let mut line = if indent > 0 {
            Row::new(prefix, ink)
        } else {
            Row::default()
        };
        let pad = " ".repeat(indent);
        let mut result = Vec::new();
        let mut pos = 0;
        for span in &self.spans {
            for word in span.text.split_inclusive(char::is_whitespace) {
                if prefix == "● "
                    && word.trim_end() == "•"
                    && line.width == indent
                    && width > indent + 3
                {
                    line.push(" ", Ink::Plain);
                }
                let size = cells(word.trim_end());
                if line.width > indent
                    && (size <= width - indent || span.link.is_some())
                    && line.width + size > width
                {
                    result.push(line);
                    line = Row::new(&pad, Ink::Plain);
                    line.start = pos;
                }
                for g in word.graphemes(true) {
                    let value = match g {
                        "\t" => "    ",
                        _ if cells(g) > width - indent => "�",
                        _ => g,
                    };
                    if g == "\n" || line.width + cells(value) > width {
                        result.push(line);
                        line = Row::new(&pad, Ink::Plain);
                        line.start = pos + usize::from(g == "\n");
                    }
                    if g != "\n" {
                        let shown = if cells(value) > width - indent {
                            " "
                        } else {
                            value
                        };
                        line.part(shown, span.ink, span.link.clone());
                    }
                    pos += g.len();
                }
            }
        }
        result.push(line);
        result
    }
}

pub(crate) fn web_url(s: &str) -> Option<Url> {
    if s.contains('\\') || s.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return None;
    }
    let (scheme, rest) = s.split_once("://")?;
    if !matches!(scheme.to_ascii_lowercase().as_str(), "http" | "https") {
        return None;
    }
    let authority = rest.split(['/', '?', '#']).next()?;
    if authority.is_empty() || authority.contains('@') {
        return None;
    }
    let page = Url::parse(s).ok()?;
    (page.has_host()
        && page.username().is_empty()
        && page.password().is_none()
        && page.port() != Some(0))
    .then_some(page)
}

fn visible_destination(label: &str, page: &Url) -> bool {
    static DOMAIN: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\b[\w-]+(?:\.[\w-]+)+\b").unwrap());
    let host = page.host_str().unwrap_or_default();
    let suffix = host.rsplit_once('.').map_or("", |(_, x)| x);
    label.contains("://")
        || DOMAIN.is_match(label)
        || suffix.is_empty()
        || !suffix.chars().all(|c| c.is_ascii_alphabetic())
        || matches!(
            suffix,
            "local" | "localhost" | "internal" | "lan" | "home" | "arpa"
        )
}

fn trim_url(s: &str) -> &str {
    let mut s = s.trim_end_matches(['.', ',', ':', ';', '!', '?']);
    for (left, right) in [('(', ')'), ('[', ']'), ('{', '}')] {
        let mut extra = s
            .matches(right)
            .count()
            .saturating_sub(s.matches(left).count());
        while extra > 0 && s.ends_with(right) {
            s = s[..s.len() - 1].trim_end_matches(['.', ',', ':', ';', '!', '?']);
            extra -= 1;
        }
    }
    s
}

impl Row {
    pub fn prose(&mut self, s: &str, ink: Ink) {
        static URL: LazyLock<Regex> =
            LazyLock::new(|| Regex::new(r#"(?i)https?://[^\s<>"']+"#).unwrap());
        let mut start = 0;
        for found in URL.find_iter(s) {
            let addr = trim_url(found.as_str());
            if web_url(addr).is_some() {
                self.push(&s[start..found.start()], ink);
                self.part(addr, Ink::Link, Some(Arc::from(addr)));
                start = found.start() + addr.len();
            }
        }
        self.push(&s[start..], ink);
    }

    fn markdown_link(&mut self, label: &str, addr: &str) {
        if let Some(page) = web_url(addr) {
            if visible_destination(label, &page) && label != addr {
                self.push(label, Ink::Plain);
                self.push(" (", Ink::Muted);
                self.part(addr, Ink::Link, Some(Arc::from(addr)));
                self.push(")", Ink::Muted);
            } else {
                self.part(
                    if label.is_empty() { addr } else { label },
                    Ink::Link,
                    Some(Arc::from(addr)),
                );
            }
        } else {
            self.push(label, Ink::Plain);
            self.push(&format!(" ({addr})"), Ink::Muted);
        }
    }
}

pub(crate) fn diff_ink(s: &str) -> Ink {
    match s.chars().next() {
        Some('+') => Ink::Good,
        Some('-') => Ink::Error,
        Some('@') => Ink::Cyan,
        _ => Ink::Plain,
    }
}

pub(crate) fn markdown(s: &str) -> Row {
    use pulldown_cmark::{Event, Options, Parser, Tag, TagEnd};
    let mut row = Row::default();
    let mut link = None;
    let mut label = String::new();
    let mut bold = 0usize;
    let mut code = false;
    let mut lists = Vec::new();
    let mut gap = 0;
    let mut table_columns = 0;
    // CommonMark treats multiplication and exponentiation between numbers as emphasis.
    let protected = protect_operators(s.trim());
    let parser = Parser::new_ext(
        &protected,
        Options::ENABLE_TABLES | Options::ENABLE_TASKLISTS,
    );
    for ev in pulldown_cmark::TextMergeStream::new(parser) {
        if !matches!(ev, Event::End(_)) && !row.spans.is_empty() && gap > 0 {
            if !row.spans.last().is_some_and(|s| s.text.ends_with('\n')) {
                row.push(if gap == 1 { "\n" } else { "\n\n" }, Ink::Plain);
            }
            gap = 0;
        }
        match ev {
            Event::Start(Tag::Strong | Tag::Heading { .. } | Tag::Emphasis) => bold += 1,
            Event::End(TagEnd::Strong | TagEnd::Emphasis) => bold = bold.saturating_sub(1),
            Event::End(TagEnd::Heading(_)) => {
                bold = bold.saturating_sub(1);
                gap = 1;
            }
            Event::Start(Tag::CodeBlock(_)) => code = true,
            Event::End(TagEnd::CodeBlock) => {
                code = false;
                gap = 1;
            }
            Event::Start(Tag::Link { dest_url, .. } | Tag::Image { dest_url, .. }) => {
                label.clear();
                link = Some(clean(&dest_url));
            }
            Event::End(TagEnd::Link | TagEnd::Image) => {
                if let Some(url) = link.take() {
                    row.markdown_link(&label, &url);
                }
            }
            Event::Start(Tag::List(first)) => {
                lists.push(first);
                if let Some(end) = row.spans.last_mut()
                    && end.text.ends_with("\n\n")
                {
                    end.text.pop();
                }
            }
            Event::End(TagEnd::List(_)) => {
                lists.pop();
                gap = 1;
            }
            Event::Start(Tag::Item) => {
                row.push(&"  ".repeat(lists.len().saturating_sub(1)), Ink::Plain);
                if let Some(Some(n)) = lists.last_mut() {
                    row.push(&format!("{n}. "), Ink::Cyan);
                    *n = n.saturating_add(1);
                } else {
                    row.push("• ", Ink::Plain);
                }
            }
            Event::TaskListMarker(done) => row.push(if done { "☑ " } else { "☐ " }, Ink::Cyan),
            Event::Start(Tag::TableCell) => {
                if table_columns > 0 {
                    row.push(" │ ", Ink::Muted);
                }
                table_columns += 1;
            }
            Event::End(TagEnd::TableRow | TagEnd::TableHead) => {
                table_columns = 0;
                gap = 1;
            }
            Event::End(TagEnd::Item) | Event::SoftBreak | Event::HardBreak => gap = 1,
            Event::End(TagEnd::Paragraph) => gap = if lists.is_empty() { 2 } else { 1 },
            Event::Rule => {
                row.push("────", Ink::Rule);
                gap = 1;
            }
            Event::Text(ref v)
            | Event::Code(ref v)
            | Event::Html(ref v)
            | Event::InlineHtml(ref v) => {
                // Entity decoding can produce controls even if the source was already clean.
                let value = clean(v);
                if link.is_some() {
                    label.push_str(&value);
                } else if code || matches!(ev, Event::Code(_)) {
                    row.push(&value, Ink::Code);
                } else {
                    row.prose(&value, if bold > 0 { Ink::Bold } else { Ink::Plain });
                }
            }
            _ => {}
        }
    }
    row
}

fn protect_operators(s: &str) -> String {
    if !s.contains('*') || !s.bytes().any(|b| b.is_ascii_digit()) {
        return s.to_owned();
    }
    let mut out = String::with_capacity(s.len());
    let mut start = 0;
    for (event, range) in pulldown_cmark::Parser::new(s).into_offset_iter() {
        if !matches!(
            event,
            pulldown_cmark::Event::Code(_)
                | pulldown_cmark::Event::Start(pulldown_cmark::Tag::CodeBlock(_))
        ) || range.start < start
        {
            continue;
        }
        escape_numeric_stars(&mut out, &s[start..range.start]);
        out.push_str(&s[range.clone()]);
        start = range.end;
    }
    escape_numeric_stars(&mut out, &s[start..]);
    out
}

fn escape_numeric_stars(out: &mut String, s: &str) {
    let mut last_digit = false;
    let mut chars = s.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '*' && last_digit {
            let mut count = 1;
            while chars.next_if_eq(&'*').is_some() {
                count += 1;
            }
            let escape = count <= 2 && chars.peek().is_some_and(char::is_ascii_digit);
            for _ in 0..count {
                if escape {
                    out.push('\\');
                }
                out.push('*');
            }
        } else {
            out.push(c);
        }
        last_digit = c.is_ascii_digit();
    }
}
