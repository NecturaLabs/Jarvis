//! Draft offsets are UTF-8 boundaries. Markers carry their own immutable payload.
//! Nothing looks up a pasted body or attachment by the text of its label.
use crate::text::{Ink, Row, cells, clean};
use serde_json::{Value, json};
use std::{ops::Range, path::Path, sync::Arc};
use unicode_segmentation::UnicodeSegmentation;

pub(crate) fn large(text: &str) -> bool {
    text.chars().nth(500).is_some() || text.lines().nth(5).is_some()
}

#[derive(Clone)]
enum Body {
    Paste(Arc<str>),
    Media {
        source: Arc<Value>,
        count: usize,
        bytes: usize,
    },
}

#[derive(Clone)]
struct Marker {
    span: Range<usize>,
    body: Body,
}

#[derive(Default, Clone)]
pub(crate) struct Draft {
    pub text: String,
    pub cursor: usize,
    pub anchor: Option<usize>,
    markers: Vec<Marker>,
}

impl Draft {
    pub fn range(&self) -> Range<usize> {
        let other = self.anchor.unwrap_or(self.cursor);
        self.cursor.min(other)..self.cursor.max(other)
    }
    pub fn move_to(&mut self, index: usize, extend: bool) {
        self.anchor = if extend {
            Some(self.anchor.unwrap_or(self.cursor))
        } else {
            None
        };
        self.cursor = if self.shell() { index.max(1) } else { index };
    }

    /// A leading `!` is the sign of shell mode. Nothing is typed before it.
    pub fn shell(&self) -> bool {
        self.text.starts_with('!')
    }

    /// Put another draft on its own line above this one, with its pasted text.
    pub fn precede(&mut self, mut other: Self) {
        if !self.text.is_empty() {
            other.text.push('\n');
        }
        let shift = other.text.len();
        other.text.push_str(&self.text);
        other.markers.extend(self.markers.drain(..).map(|mut m| {
            m.span = m.span.start + shift..m.span.end + shift;
            m
        }));
        other.cursor = shift + self.cursor;
        other.anchor = None;
        *self = other;
    }

    pub fn prev(&self, by_word: bool) -> usize {
        if let Some(m) = self.markers.iter().find(|m| m.span.end == self.cursor) {
            return m.span.start;
        }
        let mut iter = self.text[..self.cursor].grapheme_indices(true).rev();
        if by_word {
            iter.by_ref()
                .skip_while(|(_, g)| g.trim().is_empty())
                .take_while(|(_, g)| !g.trim().is_empty())
                .last()
                .map_or(0, |(i, _)| i)
        } else {
            iter.next().map_or(0, |(i, _)| i)
        }
    }
    pub fn next(&self, by_word: bool) -> usize {
        if let Some(m) = self.markers.iter().find(|m| m.span.start == self.cursor) {
            return m.span.end;
        }
        let mut iter = self.text[self.cursor..].grapheme_indices(true);
        self.cursor
            + if by_word {
                iter.by_ref()
                    .skip_while(|(_, g)| g.trim().is_empty())
                    .take_while(|(_, g)| !g.trim().is_empty())
                    .last()
                    .map_or(self.text.len() - self.cursor, |(i, g)| i + g.len())
            } else {
                iter.next().map_or(0, |(_, g)| g.len())
            }
    }
    pub fn line_start(&self) -> usize {
        self.text[..self.cursor].rfind('\n').map_or(0, |i| i + 1)
    }
    pub fn line_end(&self) -> usize {
        self.text[self.cursor..]
            .find('\n')
            .map_or(self.text.len(), |i| i + self.cursor)
    }
    pub fn word_at(&mut self, index: usize) {
        if let Some((i, word)) = self
            .text
            .split_word_bound_indices()
            .find(|(i, w)| i + w.len() > index)
        {
            self.cursor = i + word.len();
            self.anchor = Some(i);
        }
    }
    pub fn replace(&mut self, range: Range<usize>, text: &str) {
        self.markers.retain_mut(|m| {
            if m.span.end <= range.start {
                return true;
            }
            if m.span.start < range.end {
                return false;
            }
            let pos = m.span.start - range.len() + text.len();
            m.span = pos..pos + m.span.len();
            true
        });
        self.text.replace_range(range.clone(), text);
        self.move_to(range.start + text.len(), false);
    }
    pub fn insert(&mut self, s: &str) {
        self.replace(self.range(), s);
    }
    pub fn delete(&mut self, back: bool, word: bool) {
        let mut range = self.range();
        if range.is_empty() {
            if back {
                range.start = self.prev(word)
            } else {
                range.end = self.next(word)
            }
        }
        self.replace(range, "");
    }
    fn mark(&mut self, label: String, body: Body) {
        self.insert(&label);
        let span = self.cursor - label.len()..self.cursor;
        let i = self.markers.partition_point(|m| m.span.start < span.start);
        self.markers.insert(i, Marker { span, body });
    }
    pub fn paste(&mut self, s: &str, serial: &mut usize) {
        let s = clean(&s.replace("\r\n", "\n").replace('\r', "\n"));
        if large(&s) {
            self.collapse(s, serial);
        } else if !s.is_empty() {
            self.insert(&s);
        }
    }
    fn collapse(&mut self, s: String, serial: &mut usize) {
        let count = s.lines().count();
        *serial += 1;
        self.mark(
            format!(
                "[Pasted text #{serial} +{count} line{}]",
                if count == 1 { "" } else { "s" }
            ),
            Body::Paste(s.into()),
        );
    }
    pub fn attach(
        &mut self,
        source: Value,
        video: bool,
        size: usize,
        serial: &mut usize,
    ) -> Result<(), &'static str> {
        let count = if video { 4 } else { 1 };
        let (mut images, mut bytes) = (count, size);
        for m in &self.markers {
            if m.span.end > self.range().start && m.span.start < self.range().end {
                continue;
            }
            if let Body::Media {
                count, bytes: n, ..
            } = &m.body
            {
                images += count;
                bytes += n;
            }
        }
        if images > 6 {
            return Err("Up to six images or frames per message.");
        }
        if !video && size > 20 * 1024 * 1024 {
            return Err("Image exceeds 20 MiB.");
        }
        if bytes > 64 * 1024 * 1024 {
            return Err("Attachments exceed 64 MiB.");
        }
        *serial += 1;
        let label = if video {
            format!("[Video #{serial} · 4 frames]")
        } else {
            format!("[Image #{serial}]")
        };
        self.mark(
            label,
            Body::Media {
                source: Arc::new(source),
                count,
                bytes: size,
            },
        );
        Ok(())
    }
    pub fn has_media(&self) -> bool {
        self.markers
            .iter()
            .any(|m| matches!(m.body, Body::Media { .. }))
    }
    pub fn expand(&self) -> String {
        let mut pos = 0;
        let mut body = String::new();
        for m in &self.markers {
            body.push_str(&self.text[pos..m.span.start]);
            match &m.body {
                Body::Paste(text) => body.push_str(text),
                Body::Media { .. } => body.push(' '),
            }
            pos = m.span.end;
        }
        body.push_str(&self.text[pos..]);
        body.trim().into()
    }
    pub fn message(&self, kind: &str) -> Value {
        let mut msg = json!({"type":kind,"text":self.expand()});
        if self.has_media() {
            msg["attachments"] = Value::Array(
                self.markers
                    .iter()
                    .filter_map(|m| match &m.body {
                        Body::Media { source, .. } => Some(source.as_ref().clone()),
                        _ => None,
                    })
                    .collect(),
            );
        }
        msg
    }
    pub fn token(&self) -> Option<Range<usize>> {
        let s = &self.text[..self.cursor];
        if s.starts_with('/')
            && !self.text.contains(char::is_whitespace)
            && self.cursor == self.text.len()
        {
            return Some(0..self.cursor);
        }
        let at = s.rfind('@')?;
        (s[..at].chars().next_back().is_none_or(char::is_whitespace)
            && !s[at..].contains(char::is_whitespace))
        .then_some(at..self.cursor)
    }

    pub fn layout(&self, width: usize) -> Editor {
        let indent = if width > 2 { 2 } else { 0 };
        let sign = if self.shell() { "! " } else { "❯ " };
        let mut line = Row::new(if indent == 2 { sign } else { "" }, Ink::Pink);
        let mut rows = vec![];
        let mut cursor = (0, indent);
        let mut positions = vec![];
        let selection = self.range();
        let mut word_start = true;
        for (i, g) in self
            .text
            .grapheme_indices(true)
            .chain(std::iter::once((self.text.len(), "")))
        {
            let display = match g {
                "\t" => "    ",
                // Already shown as the sign.
                "!" if i == 0 && indent == 2 => "",
                _ => g,
            };
            let display = if cells(display) > width - indent {
                "�"
            } else {
                display
            };
            let whitespace = g.chars().next().is_some_and(char::is_whitespace);
            let wrap_word = word_start && !whitespace && line.width > indent && {
                let word = self.text[i..].split_whitespace().next().unwrap_or("");
                let length = cells(word);
                length <= width - indent && line.width + length > width
            };
            word_start = whitespace;
            if g != "\n"
                && (wrap_word || line.width >= width || line.width + cells(display) > width)
            {
                rows.push(line);
                line = Row::new(&" ".repeat(indent), Ink::Plain);
                line.start = i;
            }
            let point = (rows.len(), line.width);
            positions.push((point, i));
            if i <= self.cursor {
                cursor = point;
            }
            if g == "\n" {
                rows.push(line);
                line = Row::new(&" ".repeat(indent), Ink::Plain);
                line.start = i + 1;
            } else {
                line.push(
                    display,
                    if selection.contains(&i) {
                        Ink::Selected
                    } else {
                        Ink::Plain
                    },
                );
            }
        }
        rows.push(line);
        Editor {
            rows,
            positions,
            cursor,
        }
    }
}

pub(crate) type Point = (usize, usize);
pub(crate) struct Editor {
    pub rows: Vec<Row>,
    positions: Vec<(Point, usize)>,
    pub cursor: Point,
}

impl Editor {
    pub fn hit(&self, y: usize, x: usize) -> usize {
        let first = self.positions.partition_point(|&((row, _), _)| row < y);
        let end = self.positions.partition_point(|&(p, _)| p <= (y, x));
        let i = end
            .saturating_sub(1)
            .max(first)
            .min(self.positions.len() - 1);
        self.positions[i].1
    }
    pub fn vertical(&self, down: bool) -> Option<usize> {
        let (y, x) = self.cursor;
        let y = if down { y + 1 } else { y.checked_sub(1)? };
        (y < self.rows.len()).then(|| self.hit(y, x))
    }
}

pub(crate) fn media_path(text: &str) -> Option<(Value, bool)> {
    let text = text.trim();
    let text = text
        .strip_prefix('"')
        .and_then(|s| s.strip_suffix('"'))
        .or_else(|| text.strip_prefix('\'').and_then(|s| s.strip_suffix('\'')))
        .unwrap_or(text);
    if text.chars().any(char::is_control) {
        return None;
    }
    let path = if text.starts_with("file://") {
        let url = url::Url::parse(text).ok()?;
        if !matches!(url.host_str(), None | Some("localhost"))
            || url.query().is_some()
            || url.fragment().is_some()
        {
            return None;
        }
        url.to_file_path().ok()?
    } else {
        Path::new(text).to_owned()
    };
    let local = path.to_str()?;
    if !path.is_absolute()
        || local.starts_with("//")
        || local.starts_with(r"\\")
        || local.chars().any(char::is_control)
        || clean(local) != local
    {
        return None;
    }
    let ext = path.extension()?.to_str()?.to_ascii_lowercase();
    let video = match ext.as_str() {
        "png" | "jpg" | "jpeg" | "webp" | "gif" | "bmp" => false,
        "mp4" | "mov" | "m4v" | "webm" | "mkv" => true,
        _ => return None,
    };
    Some((json!({"path":local}), video))
}
