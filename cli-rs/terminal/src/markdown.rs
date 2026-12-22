//! Keep the logical text and its byte offsets independent of terminal width.
use super::{Ink, Row, Span, cells, clean, diff_ink, protect_operators};
use pulldown_cmark::{
    Alignment, CodeBlockKind, Event, Options, Parser, Tag, TagEnd, TextMergeStream,
};
use std::{mem, ops::Range, sync::Arc};
use unicode_segmentation::UnicodeSegmentation;

#[path = "markdown_code.rs"]
mod code;
pub(super) use code::CodeSelection;
pub(crate) use code::highlight;

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(super) struct Layout {
    lines: Vec<Line>,
    bytes: usize,
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
struct Line {
    start: usize,
    first: String,
    rest: String,
    body: Range<usize>,
    code: bool,
    grid: Option<Grid>,
}

#[derive(Default)]
struct Document {
    row: Row,
    layout: Layout,
    current: Row,
    // The first line gets the item marker, later lines get a hanging indent.
    first: Option<String>,
    indent: String,
    gap: bool,
}

impl Document {
    fn finish(mut self) -> Row {
        self.flush();
        if !self.layout.lines.is_empty() {
            self.row.layout = Some(Box::new(self.layout));
        }
        self.row
    }

    /// The blank line owed after a finished block, at the current indent.
    fn blank(&mut self) {
        if mem::take(&mut self.gap) && !self.layout.lines.is_empty() {
            self.append(
                Row::default(),
                Line {
                    first: self.indent.clone(),
                    rest: self.indent.clone(),
                    ..Line::default()
                },
            );
        }
    }

    fn line(&mut self, body: Row, code: bool, grid: Option<Grid>) {
        self.blank();
        let first = self.first.take().unwrap_or_else(|| self.indent.clone());
        let line = Line {
            first,
            rest: self.indent.clone(),
            code,
            grid,
            ..Line::default()
        };
        self.append(body, line);
    }

    fn append(&mut self, body: Row, mut line: Line) {
        if !self.layout.lines.is_empty() {
            self.row.spans.push(Span {
                text: "\n".into(),
                ink: Ink::Plain,
                link: None,
            });
            self.layout.bytes += 1;
        }
        line.start = self.layout.bytes;
        self.row.push(&line.first, Ink::Plain);
        self.layout.bytes +=
            line.first.len() + body.spans.iter().map(|s| s.text.len()).sum::<usize>();
        // Reserve the labels in the logical offsets at every width.
        if let Some(grid) = &line.grid
            && !grid.header
        {
            self.layout.bytes += grid.labels.iter().map(|c| c.len() + 2).sum::<usize>();
        }
        let start = self.row.spans.len();
        self.row.width += body.width;
        self.row.spans.extend(body.spans);
        line.body = start..self.row.spans.len();
        self.layout.lines.push(line);
    }

    fn flush(&mut self) {
        if !self.current.spans.is_empty() {
            let body = mem::take(&mut self.current);
            self.line(body, false, None);
        }
    }
}

impl Layout {
    pub(super) fn wrap(&self, source: &Row, width: usize, prefix: &str, ink: Ink) -> Vec<Row> {
        let mut rows = vec![];
        let prefix = if cells(prefix) + 2 <= width {
            prefix
        } else {
            ""
        };
        let pad = " ".repeat(cells(prefix));
        let available = width - pad.len();
        for line in &self.lines {
            let spans = &source.spans[line.body.clone()];
            let first = if rows.is_empty() { prefix } else { &pad };
            let indent = cells(&line.first);
            let (marker, rest) = if indent + 2 <= available {
                (line.first.as_str(), line.rest.as_str())
            } else {
                ("", "")
            };

            let mut head = Row::new(first, ink);
            head.push(marker, Ink::Plain);
            head.start = line.start;
            let mut next = Row::new(&pad, Ink::Plain);
            next.push(rest, Ink::Plain);
            if line.code {
                code::wrap(&mut rows, spans, width, head, next);
            } else if let Some(grid) = &line.grid {
                grid.wrap(&mut rows, spans, width, head, &next);
            } else {
                prose(&mut rows, spans, width, head, &next);
            }
        }
        for row in &mut rows {
            row.markdown = true;
        }
        // History can append timing after the Markdown body.
        let end = self.lines.last().map_or(0, |l| l.body.end);
        if end < source.spans.len() {
            let mut tail = Row::default();
            for span in &source.spans[end..] {
                tail.part(&span.text, span.ink, span.link.clone());
            }
            let extra = tail.wrap(width, &pad, Ink::Plain);
            for mut row in extra.into_iter().skip(1) {
                row.start += self.bytes;
                rows.push(row);
            }
        }
        rows
    }
}

pub(crate) fn literal(s: &str) -> Row {
    let mut doc = Document::default();
    for line in s.lines() {
        doc.line(Row::new(line, Ink::Plain), true, None);
    }
    doc.finish()
}

pub(crate) fn markdown(s: &str) -> Row {
    let mut doc = Document::default();
    // A standalone unified diff is literal, including the leading context space.
    let mut lines = s.lines();
    if s.starts_with("diff --git ")
        || (lines.next().is_some_and(|l| l.starts_with("--- "))
            && lines.next().is_some_and(|l| l.starts_with("+++ "))
            && lines.next().is_some_and(|l| l.starts_with("@@ ")))
    {
        for line in clean(s).lines() {
            doc.line(Row::new(line, diff_ink(line)), true, None);
        }
        return doc.finish();
    }
    let mut lists = Vec::new();
    let mut parents = Vec::new();
    let mut style = vec![Ink::Plain];
    let mut table = Table::default();
    let mut link = None;
    let mut label = String::new();
    let mut language = None;
    let mut literal = String::new();
    // CommonMark can parse numeric multiplication and exponentiation as emphasis.
    let protected = protect_operators(s);
    let parser = Parser::new_ext(
        &protected,
        Options::ENABLE_TABLES | Options::ENABLE_TASKLISTS,
    );
    for event in TextMergeStream::new(parser) {
        let ink = *style.last().unwrap();
        match event {
            Event::Start(Tag::Strong) => style.push(Ink::Bold),
            Event::Start(Tag::Emphasis) => style.push(Ink::Pink),
            Event::Start(Tag::Heading { .. }) => {
                doc.flush();
                style.push(Ink::Active);
            }
            Event::End(TagEnd::Strong | TagEnd::Emphasis | TagEnd::Heading(_)) => {
                style.pop();
                if matches!(event, Event::End(TagEnd::Heading(_))) {
                    doc.flush();
                    doc.gap = lists.is_empty();
                }
            }
            Event::Start(Tag::BlockQuote(_)) => {
                doc.flush();
                doc.blank();
                parents.push(doc.indent.len());
                doc.indent.push_str("│ ");
                if let Some(first) = &mut doc.first {
                    first.push_str("│ ");
                }
            }
            Event::End(TagEnd::BlockQuote(_)) => {
                doc.flush();
                doc.indent.truncate(parents.pop().unwrap());
                doc.gap = false;
            }
            Event::Start(Tag::CodeBlock(kind)) => {
                doc.flush();
                language = Some(match kind {
                    CodeBlockKind::Fenced(info) => info
                        .split_whitespace()
                        .next()
                        .unwrap_or("")
                        .to_ascii_lowercase(),
                    CodeBlockKind::Indented => String::new(),
                });
            }
            Event::End(TagEnd::CodeBlock) => {
                let lang = language.take().unwrap();
                for line in literal.lines() {
                    doc.line(code::highlight(line, &lang), true, None);
                }
                literal.clear();
                doc.gap = lists.is_empty();
            }
            Event::Start(Tag::Link { dest_url, .. } | Tag::Image { dest_url, .. })
                if link.is_none() =>
            {
                label.clear();
                link = Some(clean(&dest_url));
            }
            Event::End(TagEnd::Link | TagEnd::Image) => {
                if let Some(url) = link.take() {
                    doc.current.markdown_link(&label, &url);
                }
            }
            Event::Start(Tag::List(first)) => {
                doc.flush();
                doc.gap = false;
                lists.push(first);
            }
            Event::End(TagEnd::List(_)) => {
                doc.flush();
                lists.pop();
                doc.gap = lists.is_empty();
            }
            Event::Start(Tag::Item) => {
                doc.flush();
                parents.push(doc.indent.len());
                let marker = if let Some(Some(n)) = lists.last_mut() {
                    let marker = format!("{n}. ");
                    *n = n.saturating_add(1);
                    marker
                } else {
                    "- ".into()
                };
                doc.first = Some(format!("{}{marker}", doc.indent));
                doc.indent.push_str(&" ".repeat(cells(&marker)));
            }
            Event::TaskListMarker(done) if let Some(first) = &mut doc.first => {
                first.push_str(if done { "✓ " } else { "□ " });
                doc.indent.push_str("  ");
            }
            Event::End(TagEnd::Item) => {
                doc.flush();
                if doc.first.is_some() {
                    doc.line(Row::default(), false, None);
                }
                doc.indent.truncate(parents.pop().unwrap());
            }
            Event::Start(Tag::Table(align)) => {
                doc.flush();
                table.align = align;
            }
            Event::Start(Tag::TableHead | Tag::TableRow) => table.rows.push(vec![]),
            Event::End(TagEnd::TableCell) => {
                // Table cells are single-line, including decoded whitespace entities.
                doc.current.width = 0;
                for span in &mut doc.current.spans {
                    if span.text.contains(['\n', '\t']) {
                        span.text = span.text.replace(['\n', '\t'], " ");
                    }
                    doc.current.width += cells(&span.text);
                }
                table
                    .rows
                    .last_mut()
                    .unwrap()
                    .push(mem::take(&mut doc.current));
            }
            Event::End(TagEnd::Table) => mem::take(&mut table).render(&mut doc),
            Event::HardBreak if link.is_some() => label.push('\n'),
            Event::SoftBreak if link.is_some() => label.push(' '),
            Event::SoftBreak => doc.current.push(" ", ink),
            Event::HardBreak => doc.flush(),
            Event::End(TagEnd::Paragraph) => {
                doc.flush();
                doc.gap = lists.is_empty();
            }
            Event::Rule => {
                doc.flush();
                doc.line(Row::new("────", Ink::Rule), false, None);
            }
            Event::Text(ref v)
            | Event::Code(ref v)
            | Event::Html(ref v)
            | Event::InlineHtml(ref v) => {
                // Entities can decode into controls even when the source was clean.
                let value = clean(v);
                if link.is_some() {
                    label.push_str(&value);
                } else if language.is_some() {
                    literal.push_str(&value);
                } else if matches!(event, Event::Code(_)) {
                    doc.current.push(&value, Ink::Name);
                } else {
                    doc.current.prose(&value, ink);
                }
            }
            Event::End(TagEnd::HtmlBlock) => doc.flush(),
            _ => {}
        }
    }
    doc.finish()
}

// A word can run across several styles, including the punctuation after a link.
fn prose(out: &mut Vec<Row>, spans: &[Span], width: usize, mut row: Row, next: &Row) {
    let mut offset = row.start;
    let mut glyphs = spans
        .iter()
        .flat_map(|s| s.text.graphemes(true).map(move |g| (s, g)));
    let mut between = 0;
    let mut word_start = true;
    while let Some((span, g)) = glyphs.next() {
        if g == "\n" {
            out.push(row);
            row = next.clone();
            row.start = offset + 1;
            between = 0;
            word_start = true;
        } else if g.trim().is_empty() {
            between += 1;
            word_start = true;
        } else {
            if word_start && row.width > next.width {
                let size = cells(g)
                    + glyphs
                        .clone()
                        .take_while(|(_, g)| !g.trim().is_empty())
                        .map(|(_, g)| cells(g))
                        .sum::<usize>();
                if row.width + between + size > width {
                    out.push(row);
                    row = next.clone();
                    row.start = offset;
                } else {
                    for _ in 0..between {
                        let ink = if row.spans.last().is_some_and(|s| s.ink == span.ink) {
                            span.ink
                        } else {
                            Ink::Plain
                        };
                        row.push(" ", ink);
                    }
                }
            }
            between = 0;
            word_start = false;
            let shown = if cells(g) > width - next.width {
                "�"
            } else {
                g
            };
            if row.width + cells(shown) > width {
                out.push(row);
                row = next.clone();
                row.start = offset;
            }
            row.part(shown, span.ink, span.link.clone());
        }
        offset += g.len();
    }
    out.push(row);
}

#[derive(Default)]
struct Table {
    align: Vec<Alignment>,
    rows: Vec<Vec<Row>>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct Cell {
    spans: Range<usize>,
    before: usize,
    after: usize,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct Grid {
    labels: Arc<[String]>,
    width: usize,
    cells: Vec<Cell>,
    header: bool,
}

impl Table {
    fn render(self, doc: &mut Document) {
        let Some(headers) = self.rows.first() else {
            return;
        };
        let labels: Arc<[String]> = headers.iter().map(Row::text).collect();
        let mut widths = vec![0; headers.len()];
        for row in &self.rows {
            for (width, cell) in widths.iter_mut().zip(row) {
                *width = (*width).max(cell.width);
            }
        }
        let width = widths.iter().sum::<usize>() + widths.len().saturating_sub(1) * 3;
        for (index, row) in self.rows.into_iter().enumerate() {
            let mut body = Row::default();
            let mut grid = Grid {
                labels: labels.clone(),
                width,
                cells: vec![],
                header: index == 0,
            };
            for (i, mut cell) in row.into_iter().enumerate() {
                if i > 0 {
                    body.spans.push(Span {
                        text: " │ ".into(),
                        ink: Ink::Muted,
                        link: None,
                    });
                    body.width += 3;
                }
                if grid.header {
                    for span in &mut cell.spans {
                        if span.ink == Ink::Plain {
                            span.ink = Ink::Bold;
                        }
                    }
                }
                let start = body.spans.len();
                let padding = widths[i] - cell.width;
                let before = match self.align[i] {
                    Alignment::Right => padding,
                    Alignment::Center => padding / 2,
                    _ => 0,
                };
                body.width += cell.width;
                body.spans.extend(cell.spans);
                grid.cells.push(Cell {
                    spans: start..body.spans.len(),
                    before,
                    after: padding - before,
                });
            }
            doc.line(body, false, Some(grid));
        }
    }
}

impl Grid {
    fn wrap(&self, rows: &mut Vec<Row>, spans: &[Span], width: usize, mut head: Row, next: &Row) {
        if head.width + self.width <= width {
            for (i, cell) in self.cells.iter().enumerate() {
                if i > 0 {
                    head.push(" │ ", Ink::Muted);
                }
                head.push(&" ".repeat(cell.before), Ink::Plain);
                for s in &spans[cell.spans.clone()] {
                    head.part(&s.text, s.ink, s.link.clone());
                }
                head.push(&" ".repeat(cell.after), Ink::Plain);
            }
            rows.push(head);
            return;
        }
        let mut start = head.start;
        for (label, cell) in self.labels.iter().zip(&self.cells) {
            let mut field = Row::default();
            if !self.header {
                field.push(label, Ink::Bold);
                field.push(": ", Ink::Muted);
            }
            field.spans.extend_from_slice(&spans[cell.spans.clone()]);
            head.start = start;
            start += field.spans.iter().map(|s| s.text.len()).sum::<usize>() + 3;
            prose(rows, &field.spans, width, head, next);
            head = next.clone();
        }
    }
}
