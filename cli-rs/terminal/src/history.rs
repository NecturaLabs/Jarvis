use crate::{
    field,
    text::{Ink, Row, Tint, cells, clean, diff_ink, fit, markdown, masked},
};
use serde_json::Value;
use std::time::Duration;
use unicode_segmentation::UnicodeSegmentation;
/// Longest result kept for one call, in characters.
const DETAIL: usize = 8192;
/// Transcript rows needed before blocks get a blank line between them.
const ROOMY: usize = 7;
const BRANCH: &str = "  ⎿  ";

/// The start of a long command: two lines and 160 characters, as Claude Code shows it.
fn folded(input: &str) -> String {
    let mut short: String = input
        .lines()
        .take(2)
        .collect::<Vec<_>>()
        .join("\n")
        .chars()
        .take(160)
        .collect();
    if short.len() < input.len() {
        short.truncate(short.trim_end().len());
        short.push('…');
    }
    short
}
const UNFOLD: &str = " (ctrl+o to expand)";

pub(crate) fn clock(hour: i8, minute: i8, mode: &str) -> String {
    if mode == "24h" {
        format!("{hour:02}:{minute:02}")
    } else {
        format!(
            "{}:{minute:02} {}",
            (hour + 11) % 12 + 1,
            if hour >= 12 { "PM" } else { "AM" }
        )
    }
}

pub(crate) fn retime(timing: &str, mode: &str) -> String {
    fn parse(s: &str) -> Option<(i8, i8)> {
        let (s, period) = s.split_once(' ').unwrap_or((s, ""));
        let (h, m) = s.split_once(':')?;
        if h.len() > 2 || m.len() != 2 || !h.bytes().chain(m.bytes()).all(|b| b.is_ascii_digit()) {
            return None;
        }
        let (h, m) = (h.parse::<i8>().ok()?, m.parse::<i8>().ok()?);
        let hour = match period {
            "AM" | "PM" if (1..=12).contains(&h) => h % 12 + if period == "PM" { 12 } else { 0 },
            "" if h < 24 => h,
            _ => return None,
        };
        (m < 60).then_some((hour, m))
    }
    if let Some((stats, label)) = timing.rsplit_once(" · ")
        && let Some((h, m)) = parse(label)
    {
        format!("{stats} · {}", clock(h, m, mode))
    } else {
        timing.into()
    }
}

pub(crate) fn timing(event: &Value, elapsed: Duration, estimate: Option<f64>) -> String {
    if let Some(given) = event["timing"].as_str() {
        return clean(given);
    }
    let secs = event["elapsed"].as_f64().unwrap_or(elapsed.as_secs_f64());
    let mut text = match event["blocked"].as_u64().unwrap_or(0) {
        0 => "Done in ".to_owned(),
        1 => "1 action blocked · ".to_owned(),
        n => format!("{n} actions blocked · "),
    };
    text.push_str(&crate::app::format_elapsed((secs.round() as u64).max(1)));
    let rate = event["tps"].as_f64().filter(|r| *r > 0.);
    if let Some(n) = rate.or(estimate).filter(|r| r.is_finite() && *r > 0.) {
        text.push_str(&format!(" · {} TPS", n.round().max(1.)));
    }
    let now = jiff::Zoned::now();
    let label = event["clock"]
        .as_str()
        .map(clean)
        .unwrap_or_else(|| clock(now.hour(), now.minute(), "24h"));
    format!("{text} · {label}")
}

#[derive(Clone, Copy, PartialEq)]
pub(crate) enum Role {
    Question,
    Command,
    Reply,
    Output,
    Notice,
    Error,
    Tool,
    Aside,
    Info,
    Help,
}

/// One line of a result: its number in the file, what happened to it, and its text.
struct Line {
    number: Option<u64>,
    sign: char,
    text: String,
}

/// The part of each changed line that differs from the line it replaces, in cells. Empty when a
/// line has no counterpart or little in common with it.
fn changed_words(lines: &[Line]) -> Vec<std::ops::Range<usize>> {
    let mut found = vec![0..0; lines.len()];
    let run = |from: usize, sign: char| lines[from..].iter().take_while(|l| l.sign == sign).count();
    let mut at = 0;
    while at < lines.len() {
        let gone = run(at, '-');
        let fresh = run(at + gone, '+');
        if gone > 0 && gone == fresh {
            for i in at..at + gone {
                let (old, new) = (&lines[i].text, &lines[i + gone].text);
                let (a, b): (Vec<_>, Vec<_>) = (
                    old.split_word_bounds().collect(),
                    new.split_word_bounds().collect(),
                );
                let head = a.iter().zip(&b).take_while(|(x, y)| x == y).count();
                let tail = a[head..]
                    .iter()
                    .rev()
                    .zip(b[head..].iter().rev())
                    .take_while(|(x, y)| x == y)
                    .count();
                let span = |words: &[&str]| {
                    let from = cells(&words[..head].concat());
                    from..from + cells(&words[head..words.len() - tail].concat())
                };
                let (before, after) = (span(&a), span(&b));
                // A line that is mostly new reads better in one colour.
                if (before.len() + after.len()) * 5 <= (cells(old) + cells(new)) * 3 {
                    found[i] = before;
                    found[i + gone] = after;
                }
            }
        }
        at += (gone + fresh).max(1);
    }
    found
}

struct Block {
    role: Role,
    text: String,
    detail: String,
    input: String,
    summary: String,
    lines: Vec<Line>,
    fold: usize,
    timing: String,
    expanded: bool,
    group: Option<&'static str>,
    calls: usize,
    targets: Vec<String>,
    outcome: Ink,
    /// The line that says older work was summarized.
    compacted: bool,
    rows: Vec<Row>,
}

impl Block {
    fn new(role: Role, text: String) -> Self {
        Self {
            role,
            text,
            detail: String::new(),
            input: String::new(),
            summary: String::new(),
            lines: vec![],
            fold: 0,
            timing: String::new(),
            expanded: false,
            group: None,
            calls: 1,
            targets: vec![],
            outcome: Ink::Good,
            compacted: false,
            rows: vec![],
        }
    }
    /// A tool call as Claude Code shows it: the call, then its result on a branch below.
    fn tool(&self, width: usize, numbers: &str) -> Vec<Row> {
        let mut head = Row::new(
            &self.text,
            if self.compacted {
                Ink::Muted
            } else {
                Ink::Bold
            },
        );
        let hidden = self.lines.len().saturating_sub(self.fold);
        // One more line takes no more room than saying that it is hidden.
        let hidden = if self.expanded || hidden == 1 {
            0
        } else {
            hidden
        };
        let more = !self.expanded && self.lines.is_empty() && !self.detail.is_empty();
        let mut body: Vec<(Row, bool)> = vec![];
        if self.calls > 1 {
            if !self.expanded {
                head.push(UNFOLD, Ink::Muted);
                if !self.targets.is_empty() {
                    let room = width.saturating_sub(cells(BRANCH));
                    let mut shown = self.targets.join("  ");
                    if cells(&shown) > room || self.calls > self.targets.len() {
                        shown = format!(
                            "{}  +{}",
                            fit(&self.targets[0], room.saturating_sub(6)),
                            self.calls - 1
                        );
                    }
                    body.push((Row::new(&shown, Ink::Muted), true));
                }
            }
        } else {
            if !self.input.is_empty() {
                let input = if self.expanded {
                    self.input.clone()
                } else {
                    folded(&self.input)
                };
                head.push(&format!("({input})"), Ink::Plain);
            }
            if self.summary.is_empty() {
                if more && self.compacted {
                    head.push(" (ctrl+o to see full summary)", Ink::Muted);
                } else if more {
                    head.push(UNFOLD, Ink::Muted);
                }
            } else {
                let ink = match self.outcome {
                    Ink::Danger => Ink::Error,
                    Ink::Warn => Ink::Warn,
                    _ => Ink::Plain,
                };
                let mut row = Row::default();
                if ink == Ink::Plain && self.lines.iter().any(|l| l.number.is_some()) {
                    // "Added 2 lines, removed 1 line" and "Wrote 14 lines to a.ts".
                    let (counts, path) = match self.summary.split_once(" to ") {
                        Some((counts, path)) => (format!("{counts} to "), path),
                        None => (self.summary.clone(), ""),
                    };
                    for word in counts.split_inclusive(' ') {
                        let count = word.starts_with(|c: char| c.is_ascii_digit());
                        row.push(word, if count { Ink::Bold } else { ink });
                    }
                    row.push(path, Ink::Bold);
                } else {
                    row.push(&self.summary, ink);
                }
                if more && self.summary != self.detail {
                    row.push(UNFOLD, Ink::Muted);
                }
                body.push((row, false));
            }
        }
        let digits = self
            .lines
            .iter()
            .filter_map(|l| l.number)
            .max()
            .map_or(0, |n| n.to_string().len());
        let language = self.input.rsplit_once('.').map_or("", |(_, end)| end);
        let words = changed_words(&self.lines);
        let signs = self.lines.iter().any(|l| l.sign != ' ');
        for (at, line) in self.lines[..self.lines.len() - hidden].iter().enumerate() {
            let mut row = Row::default();
            if line.sign == '…' {
                row.push(&format!(" {:>digits$}", "…"), Ink::Muted);
                body.push((row, true));
                continue;
            }
            let ink = match line.sign {
                '+' => Ink::Good,
                '-' => Ink::Error,
                _ if self.outcome == Ink::Danger => Ink::Error,
                _ => Ink::Plain,
            };
            if let Some(n) = line.number {
                let changed = matches!(line.sign, '+' | '-');
                let quiet = if changed { ink } else { Ink::Muted };
                row.push(&format!(" {n:>digits$} "), quiet);
                // A new file has no signs, so it needs no column for them.
                if signs {
                    row.push(&line.sign.to_string(), ink);
                }
                let from = row.width;
                // What is gone needs no code colours.
                let language = if line.sign == '-' { "" } else { language };
                for span in crate::text::highlight(&line.text, language).spans {
                    row.push(&span.text, span.ink);
                }
                if changed {
                    let words = words[at].clone();
                    row.tint = Some(Tint {
                        added: line.sign == '+',
                        from: 0,
                        words: from + words.start..from + words.end,
                    });
                }
            } else {
                row.push(&line.text, ink);
            }
            body.push((row, !self.expanded));
        }
        if hidden > 0 {
            let text = format!(
                "… +{} lines{UNFOLD}",
                crate::figures(&crate::grouped(hidden as u64), numbers)
            );
            body.push((Row::new(&text, Ink::Muted), true));
        }
        if self.expanded && self.lines.is_empty() && self.detail != self.summary {
            for line in self.detail.lines() {
                body.push((Row::new(line, diff_ink(line)), false));
            }
        }
        let bullet = if self.compacted { "✻ " } else { "● " };
        let mut rows = head.wrap(width, bullet, self.outcome);
        let room = width.saturating_sub(cells(BRANCH)).max(1);
        for (i, (mut row, one_line)) in body.into_iter().enumerate() {
            // A folded result keeps one row per line.
            if one_line && row.width > room {
                row.crop(room - 1);
                row.push("…", Ink::Muted);
            }
            let mark = if i == 0 { BRANCH } else { "     " };
            let tint = row.tint.take();
            let mut wrapped = row.wrap(width, mark, Ink::Muted);
            if let Some(mut tint) = tint {
                let indent = cells(BRANCH);
                tint.from = indent;
                tint.words = if wrapped.len() == 1 {
                    tint.words.start + indent..tint.words.end + indent
                } else {
                    0..0
                };
                for row in &mut wrapped {
                    row.tint = Some(tint.clone());
                }
            }
            rows.extend(wrapped);
        }
        for (i, row) in rows.iter_mut().enumerate() {
            row.start = i;
        }
        rows
    }
    fn call(&self) -> String {
        if self.input.is_empty() {
            self.text.clone()
        } else {
            format!("{}({})", self.text, self.input)
        }
    }
    fn layout(&mut self, width: usize, mode: &str, numbers: &str) {
        if !self.rows.is_empty() {
            return;
        }
        if self.role == Role::Tool {
            self.rows = self.tool(width, numbers);
            return;
        }
        let (body, marker, ink) = match self.role {
            Role::Question | Role::Command => {
                let mut row = Row::default();
                let shell = self.text.strip_prefix('!');
                let shell = shell.filter(|_| self.role == Role::Command);
                row.prose(shell.map_or(&self.text, str::trim_start), Ink::Plain);
                (row, if shell.is_some() { "! " } else { "❯ " }, Ink::Pink)
            }
            Role::Output => (crate::text::literal(&self.text), BRANCH, Ink::Muted),
            Role::Reply => (markdown(&self.text), "● ", Ink::Cyan),
            Role::Notice => (Row::new(&self.text, Ink::Warn), "· ", Ink::Warn),
            Role::Error => (
                Row::new(&format!("Error: {}", self.text), Ink::Danger),
                "· ",
                Ink::Danger,
            ),
            Role::Aside => (Row::new(&self.text, Ink::Muted), BRANCH, Ink::Muted),
            Role::Info => (Row::new(&self.text, Ink::Plain), "", Ink::Plain),
            Role::Help => {
                let mut row = Row::default();
                if self.detail.is_empty() {
                    row.push(&self.text, Ink::Bold);
                } else {
                    row.push(
                        &self.text,
                        if self.text.starts_with('/') {
                            Ink::Cyan
                        } else {
                            Ink::Plain
                        },
                    );
                    let column = if self.text.starts_with('/') { 16 } else { 20 };
                    let stacked = width < 40 || cells(&self.text) + 2 > column;
                    let indent = if stacked {
                        2.min(width.saturating_sub(1))
                    } else {
                        column
                    };
                    let detail = crate::menu::hints(&self.detail, usize::MAX);
                    if !stacked {
                        row.push(&" ".repeat(column - cells(&self.text)), Ink::Plain);
                    }
                    for (i, part) in detail
                        .wrap(width.saturating_sub(indent), "", Ink::Plain)
                        .into_iter()
                        .enumerate()
                    {
                        if stacked || i > 0 {
                            row.push("\n", Ink::Plain);
                            row.push(&" ".repeat(indent), Ink::Plain);
                        }
                        for span in part.spans {
                            row.push(&span.text, span.ink);
                        }
                    }
                }
                (row, "", Ink::Plain)
            }
            Role::Tool => unreachable!("laid out above"),
        };
        self.rows = body.wrap(width, marker, ink);
        if !self.timing.is_empty() {
            let end = body.text().len();
            let mut gap = Row::default();
            gap.start = end + 1;
            self.rows.push(gap);
            let timing = Row::new(
                &crate::figures(&retime(&self.timing, mode), numbers),
                Ink::Muted,
            );
            for mut row in timing.wrap(width, "✻ ", Ink::Muted) {
                row.start += end + 2;
                self.rows.push(row);
            }
        }
        if matches!(self.role, Role::Question | Role::Command) {
            for row in &mut self.rows {
                row.question = true;
            }
        }
    }
}

#[derive(Default)]
pub(crate) struct History {
    blocks: Vec<Block>,
    stream: Option<usize>,
    width: usize,
    time_format: String,
    /// How the user writes numbers, and how the rows were last laid out.
    pub numbers: String,
    laid_numbers: String,
    anchor: Option<(usize, usize)>,
    /// Blocks there were when the user last saw the end.
    seen: usize,
    scroll: isize,
    all_open: bool,
}
#[derive(Default)]
pub(crate) struct Page {
    pub rows: Vec<Row>,
    pub toggles: Vec<Option<usize>>,
}

impl History {
    pub fn plain(&self, mode: &str) -> impl Iterator<Item = String> {
        self.blocks.iter().map(move |b| {
            let speaker = match b.role {
                Role::Question | Role::Command => "You",
                Role::Reply => "Jarvis",
                _ => "Summary",
            };
            let mut line = format!("{speaker} > {}", b.text);
            if !b.timing.is_empty() {
                line.push('\n');
                line.push_str(&retime(&b.timing, mode));
            }
            line
        })
    }
    pub fn load(&mut self, messages: &Value) {
        *self = Self {
            numbers: std::mem::take(&mut self.numbers),
            ..Self::default()
        };
        for entry in messages.as_array().into_iter().flatten() {
            let content = field(entry, "content");
            let mut block = match field(entry, "role") {
                "user" => Block::new(
                    if content.starts_with(['/', '!']) {
                        Role::Command
                    } else {
                        Role::Question
                    },
                    masked(content),
                ),
                "assistant" => {
                    let mut block = Block::new(Role::Reply, clean(content));
                    block.timing = clean(field(entry, "timing"));
                    block
                }
                "summary" => Block::new(Role::Info, clean(content)),
                _ => continue,
            };
            block.expanded = self.all_open;
            self.blocks.push(block);
        }
    }
    pub fn push(&mut self, role: Role, text: &str) {
        self.blocks.push(Block::new(role, clean(text)));
    }
    pub fn show_help(&mut self, entries: Vec<(String, String)>) {
        self.anchor = Some((self.blocks.len(), 0));
        self.scroll = 0;
        for (key, detail) in entries {
            let mut block = Block::new(Role::Help, key);
            block.detail = detail;
            self.blocks.push(block);
        }
    }

    pub fn toggle(&mut self, index: Option<usize>) {
        if index.is_none() {
            self.all_open = !self.all_open;
        }
        for (i, b) in self.blocks.iter_mut().enumerate() {
            if b.role == Role::Tool && index.is_none_or(|n| n == i) {
                b.expanded = if index.is_some() {
                    !b.expanded
                } else {
                    self.all_open
                };
                b.rows.clear();
            }
        }
    }
    pub fn compacted(&mut self, summary: &str) {
        let mut block = Block::new(Role::Tool, "Conversation compacted".into());
        block.detail = masked(summary);
        block.outcome = Ink::Muted;
        block.compacted = true;
        self.blocks.push(block);
    }
    pub fn tool(&mut self, summary: &str, detail: &str) {
        let summary = masked(summary);
        let mut detail = masked(detail);
        if detail.chars().count() > DETAIL {
            let half = DETAIL / 2 - 2;
            let end = detail.char_indices().nth(half).unwrap().0;
            let start = detail.char_indices().rev().nth(half).unwrap().0;
            detail = format!("{}\n…\n{}", &detail[..end], &detail[start..]);
        }
        let mut block = Block::new(Role::Tool, summary);
        block.detail = detail;
        block.expanded = self.all_open;
        self.blocks.push(block);
    }
    pub fn end_group(&mut self) {
        if let Some(last) = self.blocks.last_mut() {
            last.group = None;
        }
    }

    pub fn activity(&mut self, event: &Value) {
        self.tool(field(event, "text"), field(event, "detail"));
        let mut next = self.blocks.pop().unwrap();
        if let Some(label) = event["label"].as_str() {
            next.text = clean(label);
            next.input = masked(field(event, "input"));
            next.summary = masked(field(event, "summary"));
            next.fold = event["fold"].as_u64().unwrap_or(0) as usize;
            next.lines = event["rows"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|row| Line {
                    number: row[0].as_u64(),
                    sign: row[1]
                        .as_str()
                        .and_then(|s| s.chars().next())
                        .unwrap_or(' '),
                    text: masked(row[2].as_str().unwrap_or_default()).replace('\t', "    "),
                })
                .collect();
        }
        if let Some(target) = event["target"].as_str() {
            next.targets.push(masked(target));
        }
        let outcome = field(event, "outcome");
        next.outcome = match outcome {
            "ok" => Ink::Good,
            "blocked" | "uncertain" => Ink::Warn,
            "failed" => Ink::Danger,
            "cancelled" => Ink::Muted,
            _ => Ink::Good,
        };
        // Only combine successful inspections. An approval always ends a run.
        next.group = match (outcome, field(event, "name")) {
            ("ok", "read_file") => Some("Read"),
            ("ok", "list_files") => Some("Listed"),
            ("ok", "search_files") => Some("Searched"),
            _ => None,
        };
        if let Some(action) = next.group
            && let Some(last) = self.blocks.last_mut()
            && last.group == next.group
        {
            if last.calls == 1 {
                last.detail = format!("{}\n{}", last.call(), last.detail);
            }
            let call = next.call();
            last.calls += 1;
            if last.targets.len() < 2 {
                last.targets.extend(next.targets);
            }
            last.text = match action {
                "Listed" => format!("{} folder listings", last.calls),
                "Searched" => format!("{} file searches", last.calls),
                _ if last.targets.len() == 2 && last.targets[0] == last.targets[1]
                    || last.calls > 2 =>
                {
                    format!("{} file reads", last.calls)
                }
                _ => format!("Read {} files", last.calls),
            };

            last.detail.push_str(&format!("\n{call}\n{}", next.detail));
            last.rows.clear();
        } else {
            self.blocks.push(next);
        }
    }

    pub fn delta(&mut self, chunk: &str) {
        if chunk.is_empty() {
            return;
        }
        self.move_stream_to_end();
        let index = *self.stream.get_or_insert_with(|| {
            self.blocks.push(Block::new(Role::Reply, String::new()));
            self.blocks.len() - 1
        });
        let b = &mut self.blocks[index];
        b.text.push_str(chunk);
        b.rows.clear();
    }
    pub fn streaming(&self) -> bool {
        self.stream.is_some()
    }
    pub fn output(&mut self, text: &str, stats: String) {
        let mut block = Block::new(Role::Output, clean(text));
        block.timing = stats;
        self.blocks.push(block);
    }

    fn move_stream_to_end(&mut self) {
        if let Some(i) = self.stream
            && i + 1 < self.blocks.len()
        {
            self.blocks[i..].rotate_left(1);
            let last = self.blocks.len() - 1;
            self.stream = Some(last);
            if let Some((block, _)) = &mut self.anchor {
                if *block == i {
                    *block = last;
                } else if *block > i && *block <= last {
                    *block -= 1;
                }
            }
        }
    }
    pub fn commit(&mut self, answer: &str, stats: String) {
        if !answer.is_empty() {
            self.move_stream_to_end();
        }
        if let Some(i) = self.stream.take() {
            let b = &mut self.blocks[i];
            b.text = if answer.is_empty() {
                clean(&b.text)
            } else {
                clean(answer)
            };
            b.timing = stats;
            b.rows.clear();
        } else if !answer.is_empty() {
            let mut b = Block::new(Role::Reply, clean(answer));
            b.timing = stats;
            self.blocks.push(b);
        }
    }
    /// Remove the newest question and all that followed it.
    pub fn take_back(&mut self) {
        let last = self.blocks.iter().rposition(|b| b.role == Role::Question);
        if let Some(at) = last {
            self.blocks.truncate(at);
            self.stream = None;
            self.follow();
        }
    }
    pub fn interrupt(&mut self) {
        if self.streaming() {
            self.commit("", String::new());
            self.push(Role::Aside, "Interrupted · partial reply");
        } else {
            self.push(Role::Aside, "Interrupted");
        }
    }
    pub fn follow(&mut self) {
        self.anchor = None;
        self.scroll = 0;
    }
    pub fn reading(&self) -> bool {
        self.anchor.is_some()
    }
    /// Messages that arrived since the user scrolled up.
    pub fn unseen(&mut self) -> usize {
        if !self.reading() {
            self.seen = self.blocks.len();
        }
        let new = self.blocks.iter().skip(self.seen);
        new.filter(|b| !matches!(b.role, Role::Tool | Role::Aside | Role::Output))
            .count()
    }
    /// Reading back, or about to once the next page is laid out.
    pub fn away(&self) -> bool {
        self.reading() || self.scroll < 0
    }
    pub fn scroll(&mut self, rows: isize) {
        self.scroll = self.scroll.saturating_add(rows);
    }

    fn layout(&mut self, width: usize, mode: &str) {
        let resize = self.width != width;
        let renumber = self.numbers != self.laid_numbers;
        for b in &mut self.blocks {
            if resize || renumber || (!b.timing.is_empty() && mode != self.time_format) {
                b.rows.clear();
            }
            b.layout(width, mode, &self.numbers);
        }
        self.laid_numbers.clone_from(&self.numbers);
        self.width = width;
        self.time_format = mode.into();
    }

    /// Whether a blank line follows this block.
    fn spaced(&self, index: usize) -> bool {
        let Some(next) = self.blocks.get(index + 1) else {
            return false;
        };
        match (self.blocks[index].role, next.role) {
            (Role::Help, Role::Help) | (_, Role::Aside) => false,
            (Role::Command, role) => {
                matches!(
                    role,
                    Role::Question | Role::Command | Role::Reply | Role::Tool
                )
            }
            _ => true,
        }
    }

    pub fn page(&mut self, width: usize, height: usize, mode: &str) -> Page {
        if height == 0 {
            return Page::default();
        }
        self.layout(width, mode);
        let mut starts = Vec::with_capacity(self.blocks.len());
        let roomy = height >= ROOMY;
        let mut end = 0;
        for (i, b) in self.blocks.iter().enumerate() {
            starts.push(end);
            end += b.rows.len() + usize::from(roomy && self.spaced(i));
        }
        let bottom = end.saturating_sub(height);
        let old = self
            .anchor
            .and_then(|(i, offset)| {
                self.blocks.get(i).map(|b| {
                    let row = b
                        .rows
                        .partition_point(|r| r.start <= offset)
                        .saturating_sub(1);
                    starts[i] + row
                })
            })
            .unwrap_or(bottom);
        let mut top = old.saturating_add_signed(self.scroll).min(bottom);
        if self.scroll != 0 {
            self.anchor = if top == bottom {
                None
            } else {
                let i = starts.partition_point(|&s| s <= top).saturating_sub(1);
                let row = self.blocks[i].rows.get(top - starts[i]);
                Some((i, row.map_or(usize::MAX, |r| r.start)))
            };
        }
        self.scroll = 0;
        let mut page = Page::default();
        if end == 0 {
            return page;
        }
        let first = starts.partition_point(|&s| s <= top).saturating_sub(1);
        if self.reading()
            && height >= 2
            && self.blocks[first].role != Role::Question
            && let Some(question) = self.blocks[..=first]
                .iter()
                .rev()
                .find(|b| matches!(b.role, Role::Question | Role::Command))
            && question.role == Role::Question
        {
            page.rows.push(question.rows[0].clone());
            page.toggles.push(None);
            let clear = self.blocks[first]
                .rows
                .get(top - starts[first])
                .is_none_or(|row| row.width == 0);
            if roomy && !clear {
                page.rows.push(Row::default());
                page.toggles.push(None);
            }
        }
        for (i, b) in self.blocks.iter().enumerate().skip(first) {
            let blank = Row::default();
            let gap = (roomy && self.spaced(i)).then_some(&blank);
            let last = b.rows.len();
            for (n, line) in b.rows.iter().chain(gap).enumerate().skip(top - starts[i]) {
                if page.rows.len() == height {
                    return page;
                }
                page.rows.push(line.clone());
                page.toggles.push(
                    (b.role == Role::Tool && (n == 0 || (!b.expanded && n < last))).then_some(i),
                );
            }
            top = starts[i] + last + usize::from(gap.is_some());
        }
        page
    }
    pub fn permanent(&mut self, width: usize, mode: &str) -> Vec<Row> {
        self.layout(width, mode);
        // Native scrollback can reflow the submitted question at any later
        // width only when it is written without our live continuation breaks.
        for block in &mut self.blocks {
            if matches!(block.role, Role::Command | Role::Question) {
                block.rows.clear();
                block.layout(usize::MAX / 2, mode, &self.numbers);
            }
        }
        self.width = 0;
        let mut rows = vec![];
        for (i, block) in self.blocks.iter().enumerate() {
            rows.extend(block.rows.iter().cloned());
            if self.spaced(i) {
                rows.push(Row::default());
            }
        }
        rows
    }
}
