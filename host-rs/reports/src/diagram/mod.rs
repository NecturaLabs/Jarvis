//! Mermaid flowcharts and sequence diagrams as drawings, looking as in the web chat.
//!
//! The text is a model's. One with a line that is not understood here, or more than fits a drawing, is
//! shown as the text it is: a drawing that silently lacks a line would mislead.

use std::fmt::Write as _;

use crate::html::{Html, escaped};

mod flow;
mod layout;
mod links;
mod sequence;

/// Longer ones are no diagram that anybody reads.
const LONGEST: usize = 12_000;
/// A wider drawing is scrolled, as its words would be too small in the width of a page.
const WIDE: f64 = 860.0;
/// The width of a letter of the drawing, roughly.
const LETTER: f64 = 7.4;

/// What a kind that is not drawn here is called.
const OTHERS: [(&str, &str); 18] = [
    ("classDiagram", "Class diagram"),
    ("classDiagram-v2", "Class diagram"),
    ("stateDiagram", "State diagram"),
    ("stateDiagram-v2", "State diagram"),
    ("erDiagram", "Entity relationship diagram"),
    ("gantt", "Gantt chart"),
    ("mindmap", "Mind map"),
    ("journey", "User journey"),
    ("timeline", "Timeline"),
    ("pie", "Pie chart"),
    ("gitGraph", "Git graph"),
    ("quadrantChart", "Quadrant chart"),
    ("requirementDiagram", "Requirement diagram"),
    ("xychart-beta", "XY chart"),
    ("sankey-beta", "Sankey diagram"),
    ("block-beta", "Block diagram"),
    ("kanban", "Kanban board"),
    ("sequenceDiagram", "Sequence diagram"),
];

/// A finished drawing.
pub struct Drawing {
    pub kind: &'static str,
    /// What it shows, in words that can be read aloud.
    pub about: String,
    svg: String,
    width: f64,
    height: f64,
}

/// What sort of diagram `code` is, for the title of one that stays text.
pub fn name(code: &str) -> &'static str {
    let first = lines(code).next().unwrap_or_default();
    let word = first
        .split([' ', '\t', ':', ';'])
        .next()
        .unwrap_or_default();
    let known = OTHERS.iter().find(|(kind, _)| *kind == word);
    match known {
        Some((_, name)) => name,
        None if is_flow(word) => "Flowchart",
        None => "Diagram",
    }
}

fn is_flow(word: &str) -> bool {
    ["flowchart", "flowchart-elk", "graph"]
        .iter()
        .any(|kind| word.eq_ignore_ascii_case(kind))
}

/// None when `code` is no diagram that can be drawn whole.
pub fn read(code: &str) -> Option<Drawing> {
    if code.len() > LONGEST {
        return None;
    }
    let mut lines = lines(code);
    let header = lines.next()?;
    let (word, rest) = header.split_once([' ', '\t', ';']).unwrap_or((header, ""));
    if is_flow(word) {
        return layout::draw(&flow::read(rest, lines)?);
    }
    if header.eq_ignore_ascii_case("sequenceDiagram") {
        return sequence::draw(&sequence::read(lines)?);
    }
    None
}

/// The lines that say something: no blank ones, comments or settings before the diagram.
fn lines(code: &str) -> impl Iterator<Item = &str> {
    let mut lines = code.lines().map(str::trim);
    let mut ahead = lines.clone().filter(|line| !line.is_empty());
    if ahead.next() == Some("---") && ahead.any(|line| line == "---") {
        lines.by_ref().find(|line| *line == "---");
        lines.by_ref().find(|line| *line == "---");
    }
    lines.filter(|line| !line.is_empty() && !line.starts_with("%%"))
}

/// A line without the comment at its end.
fn uncommented(line: &str) -> &str {
    let end = line
        .match_indices("%%")
        .find(|(at, _)| line[..*at].ends_with([' ', '\t']));
    end.map_or(line, |(at, _)| line[..at].trim_end())
}

/// The words of a label: without its quotes, with its line breaks and named characters.
fn words(raw: &str) -> String {
    let raw = raw.trim();
    let quoted = |mark: char| {
        let inside = raw.strip_prefix(mark)?.strip_suffix(mark)?;
        (!inside.contains(mark)).then_some(inside)
    };
    let raw = quoted('"').or_else(|| quoted('\'')).unwrap_or(raw);
    let mut said = String::with_capacity(raw.len());
    let mut rest = raw;
    while let Some(at) = rest.find(['<', '#', '&']) {
        said.push_str(&rest[..at]);
        rest = &rest[at..];
        let (piece, length) = match named(rest) {
            Some(found) => found,
            None => (rest.chars().next().unwrap_or(' '), 1),
        };
        said.push(piece);
        rest = &rest[length..];
    }
    said.push_str(rest);
    let lines: Vec<_> = said.split('\n').map(str::trim).collect();
    lines.join("\n").trim().to_owned()
}

/// A line break or a character written by its name or number at the start of `text`.
fn named(text: &str) -> Option<(char, usize)> {
    if text.starts_with('<') {
        let tag = &text[..=text.find('>')?];
        let is_break =
            tag.len() <= 8 && tag.to_ascii_lowercase().replace([' ', '/'], "").eq("<br>");
        return is_break.then_some(('\n', tag.len()));
    }
    let end = text.bytes().take(10).position(|byte| byte == b';')?;
    let name = &text[1..end];
    let c = match name {
        "quot" => '"',
        "amp" => '&',
        "lt" => '<',
        "gt" => '>',
        "apos" => '\'',
        "nbsp" => ' ',
        _ => char::from_u32(name.trim_start_matches('#').parse().ok()?)?,
    };
    (!c.is_control()).then_some((c, end + 1))
}

/// Coordinates to a tenth.
fn at(value: f64) -> f64 {
    let value = (value * 10.0).round() / 10.0;
    if value == 0.0 { 0.0 } else { value }
}

/// Text around a point, line by line.
fn text(svg: &mut String, class: &str, x: f64, y: f64, lines: &[&str]) {
    let top = y - (lines.len() as f64 - 1.0) * 8.0 + 4.0;
    let _ = write!(
        svg,
        "<text class=\"{class}\" x=\"{}\" y=\"{}\">",
        at(x),
        at(top)
    );
    for (row, line) in lines.iter().enumerate() {
        let down = if row == 0 { 0 } else { 16 };
        let line = escaped(line);
        let _ = write!(svg, "<tspan x=\"{}\" dy=\"{down}\">{line}</tspan>", at(x));
    }
    svg.push_str("</text>");
}

fn rect(svg: &mut String, class: &str, [x, y, w, h]: [f64; 4], round: f64) {
    let _ = write!(
        svg,
        "<rect class=\"{class}\" x=\"{}\" y=\"{}\" width=\"{}\" height=\"{}\" rx=\"{}\"></rect>",
        at(x),
        at(y),
        at(w),
        at(h),
        at(round)
    );
}

/// The head of an arrow that ends at `x`, `y` and goes the way of `dx`, `dy`.
fn head(svg: &mut String, class: &str, (x, y): (f64, f64), (dx, dy): (f64, f64)) {
    let length = dx.hypot(dy).max(0.001);
    let (dx, dy) = (dx / length, dy / length);
    let (back_x, back_y) = (x - dx * 9.0, y - dy * 9.0);
    let _ = write!(
        svg,
        "<polygon class=\"{class}\" points=\"{},{} {},{} {},{}\"></polygon>",
        at(x),
        at(y),
        at(back_x - dy * 4.0),
        at(back_y + dx * 4.0),
        at(back_x + dy * 4.0),
        at(back_y - dx * 4.0)
    );
}

impl Drawing {
    /// The drawing, and the text it was made from for whoever wants to read or copy it.
    pub fn show(&self, html: &mut Html, code: &str) {
        let (kind, about) = (self.kind, escaped(&self.about));
        let (width, height) = (at(self.width.ceil()), at(self.height.ceil()));
        let wide = if width > WIDE { " wide" } else { "" };
        html.tag(&format!(
            "<figure class=\"diagram{wide}\">\n<div class=\"plot\" tabindex=\"0\" role=\"region\" aria-label=\"{kind}\"><svg viewBox=\"0 0 {width} {height}\" width=\"{width}\" height=\"{height}\" role=\"img\" aria-label=\"{about}\">{}</svg></div>\n<details><summary>As text</summary>\n<pre aria-label=\"{kind}\"><code>",
            self.svg
        ));
        html.say(code.trim_end_matches('\n'));
        html.tag("</code></pre></details>\n</figure>\n");
    }
}
