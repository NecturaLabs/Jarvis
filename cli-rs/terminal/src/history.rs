use crate::{
    field,
    text::{Ink, Row, cells, clean, diff_ink, markdown, masked},
};
use serde_json::Value;
use std::{collections::VecDeque, time::Duration};
const STEP_LIMIT: usize = 64;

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
    let ticks = (secs * 100.).round() as u64;
    let hours = ticks / 360_000;
    let minutes = (ticks % 360_000) / 6000;
    let mut text = match event["blocked"].as_u64().unwrap_or(0) {
        0 => "Done in ".to_owned(),
        1 => "1 action blocked · ".to_owned(),
        n => format!("{n} actions blocked · "),
    };
    if hours > 0 {
        text.push_str(&format!("{hours}h {minutes}m "));
    } else if minutes > 0 {
        text.push_str(&format!("{minutes}m "));
    }
    text.push_str(&format!("{}s", (ticks % 6000) as f64 / 100.));
    let rate = event["tps"].as_f64().filter(|r| *r > 0.);
    if let Some(n) = rate.or(estimate).filter(|r| r.is_finite() && *r > 0.) {
        let prefix = if rate.is_some() { "" } else { "~" };
        let precision = usize::from(n < 100.);
        text.push_str(&format!(" · {prefix}{n:.precision$} TPS"));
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
    Info,
    Help,
}

struct Block {
    role: Role,
    text: String,
    detail: String,
    timing: String,
    expanded: bool,
    group: Option<&'static str>,
    calls: usize,
    targets: Vec<String>,
    outcome: Ink,
    rows: Vec<Row>,
}

impl Block {
    fn new(role: Role, text: String) -> Self {
        Self {
            role,
            text,
            detail: String::new(),
            timing: String::new(),
            expanded: false,
            group: None,
            calls: 1,
            targets: vec![],
            outcome: Ink::Bold,
            rows: vec![],
        }
    }
    fn layout(&mut self, width: usize, mode: &str) {
        if !self.rows.is_empty() {
            return;
        }
        let (mut body, marker, ink) = match self.role {
            Role::Question | Role::Command => {
                let mut row = Row::default();
                row.prose(&self.text, Ink::Plain);
                (row, "❯ ", Ink::Pink)
            }
            Role::Output => (crate::text::literal(&self.text), "● ", Ink::Cyan),
            Role::Reply => (markdown(&self.text), "● ", Ink::Cyan),
            Role::Notice => (Row::new(&self.text, Ink::Warn), "· ", Ink::Warn),
            Role::Error => (
                Row::new(&format!("Error: {}", self.text), Ink::Danger),
                "· ",
                Ink::Danger,
            ),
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
            Role::Tool => {
                let mut row = Row::new(&self.text, self.outcome);
                if self.calls > 1 {
                    row.push("  (", Ink::Muted);
                    row.push("Ctrl+O", Ink::Plain);
                    row.push(")", Ink::Muted);
                    if !self.expanded && !self.targets.is_empty() && width >= 18 {
                        let mut shown = self.targets.join("  ");
                        if cells(&shown) + 5 > width || self.calls > self.targets.len() {
                            shown = format!(
                                "{}  +{}",
                                crate::text::fit(&self.targets[0], width.saturating_sub(11)),
                                self.calls - 1
                            );
                        }
                        row.push("\n└─ ", Ink::Muted);
                        row.push(&shown, Ink::Cyan);
                    }
                }
                if self.expanded {
                    for line in self.detail.lines() {
                        row.push("\n", Ink::Plain);
                        row.push(line, diff_ink(line));
                    }
                }
                (row, if self.expanded { "▾ " } else { "▸ " }, Ink::Muted)
            }
        };
        if !self.timing.is_empty() {
            body.push("\n\n", Ink::Muted);
            body.push(&retime(&self.timing, mode), Ink::Muted);
        }
        self.rows = body.wrap(width, marker, ink);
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
    anchor: Option<(usize, usize)>,
    scroll: isize,
    all_open: bool,
    pub steps: VecDeque<(String, String)>,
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
        *self = Self::default();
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
    pub fn steps_full(&self) -> bool {
        self.steps.len() == STEP_LIMIT
    }
    pub fn compacted(&mut self, summary: &str) {
        if summary.is_empty() {
            self.push(Role::Info, "Compacted conversation");
            return;
        }
        let mut block = Block::new(Role::Tool, "Compacted conversation  (Ctrl+O)".into());
        block.detail = masked(summary);
        self.blocks.push(block);
    }
    pub fn tool(&mut self, summary: &str, detail: &str) {
        let summary = masked(summary);
        let mut detail = masked(detail);
        if detail.chars().count() > 8192 {
            let end = detail.char_indices().nth(4094).unwrap().0;
            let start = detail.char_indices().rev().nth(4094).unwrap().0;
            detail = format!("{}\n…\n{}", &detail[..end], &detail[start..]);
        }
        if self.steps_full() {
            self.steps.pop_front();
        }
        self.steps.push_back((summary.clone(), detail.clone()));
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
        if let Some(target) = event["target"].as_str() {
            next.targets.push(masked(target));
        }
        let outcome = field(event, "outcome");
        next.outcome = match outcome {
            "ok" => Ink::Good,
            "blocked" | "uncertain" => Ink::Warn,
            "failed" => Ink::Danger,
            "cancelled" => Ink::Muted,
            _ => Ink::Bold,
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
                last.detail = format!("{}\n{}", last.text, last.detail);
            }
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

            last.detail
                .push_str(&format!("\n{}\n{}", next.text, next.detail));
            last.rows.clear();
        } else {
            self.blocks.push(next);
        }
    }

    pub fn step(&mut self, index: usize) {
        if let Some((name, text)) = self.steps.get(index) {
            let mut lines = vec![name.clone()];
            lines.extend(
                text.lines()
                    .enumerate()
                    .map(|(i, line)| format!("{:>4} │ {line}", i + 1)),
            );
            self.push(Role::Info, &lines.join("\n"));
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
    pub fn interrupt(&mut self) {
        if self.streaming() {
            self.commit("", String::new());
            self.push(Role::Info, "Interrupted · partial reply");
        } else {
            self.push(Role::Info, "Cancelled.");
        }
    }
    pub fn follow(&mut self) {
        self.anchor = None;
        self.scroll = 0;
    }
    pub fn reading(&self) -> bool {
        self.anchor.is_some()
    }
    pub fn scroll(&mut self, rows: isize) {
        self.scroll = self.scroll.saturating_add(rows);
    }

    fn layout(&mut self, width: usize, mode: &str) {
        let resize = self.width != width;
        for b in &mut self.blocks {
            if resize || (!b.timing.is_empty() && mode != self.time_format) {
                b.rows.clear();
            }
            b.layout(width, mode);
        }
        self.width = width;
        self.time_format = mode.into();
    }

    pub fn page(&mut self, width: usize, height: usize, mode: &str) -> Page {
        if height == 0 {
            return Page::default();
        }
        self.layout(width, mode);
        let mut starts = Vec::with_capacity(self.blocks.len());
        let mut end = 0;
        for b in &self.blocks {
            starts.push(end);
            end += b.rows.len();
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
                Some((i, self.blocks[i].rows[top - starts[i]].start))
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
        }
        for (i, b) in self.blocks.iter().enumerate().skip(first) {
            for (n, line) in b.rows.iter().enumerate().skip(top - starts[i]) {
                if page.rows.len() == height {
                    return page;
                }
                page.rows.push(line.clone());
                page.toggles.push(
                    (b.role == Role::Tool && (n == 0 || (b.expanded && n == 1))).then_some(i),
                );
            }
            top = starts[i] + b.rows.len();
        }
        page
    }
    pub fn permanent(&mut self, width: usize, mode: &str) -> impl Iterator<Item = &Row> {
        self.layout(width, mode);
        // Native scrollback can reflow the submitted question at any later
        // width only when it is written without our live continuation breaks.
        for block in &mut self.blocks {
            if matches!(block.role, Role::Command | Role::Question) {
                block.rows.clear();
                block.layout(usize::MAX / 2, mode);
            }
        }
        self.width = 0;
        self.blocks.iter().flat_map(|b| b.rows.iter())
    }
}
