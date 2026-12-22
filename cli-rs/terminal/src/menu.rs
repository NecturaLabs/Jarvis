//! Menus use the same event loop as the draft. In particular, no nested stdin
//! reader can inherit keystrokes that preceded an approval.
use crate::{
    field,
    history::clock,
    text::{Ink, Row, cells, clean, diff_ink, fit},
};
use crossterm::event::{KeyCode as K, KeyEvent, KeyEventKind, KeyModifiers as M};
use serde_json::{Value, json};
use unicode_segmentation::UnicodeSegmentation;

#[derive(Debug, PartialEq)]
pub(crate) enum Action {
    Stay,
    Close,
    Submit(String),
    Fetch(&'static str),
    Answer(String),
    Reply(Value),
}

fn item(label: &str, hint: &str, width: usize, selected: bool) -> Row {
    let prefix = if selected { " ❯ " } else { "   " };
    let ink = if selected { Ink::Active } else { Ink::Plain };
    let room = width.saturating_sub(3);
    let right = if (hint == "(Recommended)" && room > 15)
        || (hint == "Current" && room > 9)
        || cells(label) + cells(hint) + 2 <= room
    {
        hint.into()
    } else if room > 15 {
        fit(hint, room / 3)
    } else {
        String::new()
    };
    let left = fit(
        label,
        room.saturating_sub(
            cells(&right)
                + if right == "Current" {
                    2
                } else {
                    usize::from(!right.is_empty())
                },
        ),
    );
    let mut row = Row::new(&fit(prefix, width), ink);
    if let Some((key, description)) = left.split_once("] ")
        && key.starts_with('[')
    {
        row.push(&format!("{key}] "), Ink::Plain);
        row.push(description, if selected { ink } else { Ink::Muted });
    } else {
        row.push(&left, ink);
    }
    if !right.is_empty() {
        row.push(
            &" ".repeat(if right == "Current" {
                2
            } else {
                width.saturating_sub(row.width + cells(&right))
            }),
            Ink::Plain,
        );
        row.push(&right, if selected { ink } else { Ink::Muted });
    }
    row
}

pub(crate) fn hints(body: &str, w: usize) -> Row {
    let mut row = Row::default();
    for part in body.split_inclusive(' ') {
        let token = part.trim_end();
        let key = !token.is_empty()
            && (matches!(token, "↑↓" | "←→" | "↑" | "↓" | "←" | "→" | "/" | "Ctrl+O")
                || token.chars().any(|c| c.is_ascii_uppercase())
                    && !token.chars().any(|c| c.is_lowercase()));
        if row.width + cells(token) > w {
            if !key {
                row.push(&fit(token, w - row.width), Ink::Muted);
            }
            break;
        }
        row.push(token, if key { Ink::Plain } else { Ink::Muted });
        if part.ends_with(' ') && row.width < w {
            row.push(" ", Ink::Muted);
        }
    }
    row
}

/// One answer is sent as it is. Several each name their question, as does one that would otherwise
/// run as a command: the model wrote the choices, and only the user may start one. Web sends the
/// same words (`responseFor`).
fn reply(answers: &[(String, String)]) -> String {
    if let [(_, answer)] = answers
        && !answer.starts_with(['/', '!'])
    {
        return answer.clone();
    }
    let lines = answers
        .iter()
        .map(|(title, answer)| format!("{title} My answer: {answer}"));
    lines.collect::<Vec<_>>().join("\n")
}

fn cancel(key: KeyEvent) -> bool {
    key.code == K::Esc || (key.modifiers == M::CONTROL && matches!(key.code, K::Char('c' | 'd')))
}

#[derive(Default)]
struct Questions {
    pending: std::collections::VecDeque<(String, Vec<String>)>,
    answers: Vec<(String, String)>,
    custom: String,
}

pub(crate) struct Picker {
    questions: Option<Box<Questions>>,
    pub title: String,
    pub choices: Vec<String>,
    pub selected: usize,
    pub current: Option<usize>,
    id: Option<Value>,
    approval: bool,
    /// The question before a chat opens. It has the whole screen.
    pub first: bool,
    deny: Option<usize>,
    wrapped: Vec<Row>,
    size: (usize, usize),
    offset: usize,
    room: usize,
    pub hit: Vec<(usize, usize)>,
}

impl Picker {
    pub fn list(labels: Vec<String>) -> Self {
        Self {
            questions: None,
            title: String::new(),
            choices: labels,
            selected: 0,
            current: None,
            id: None,
            approval: false,
            first: false,
            deny: None,
            wrapped: vec![],
            size: (0, 0),
            offset: 0,
            room: 0,
            hit: vec![],
        }
    }

    /// The questions that end a reply. What comes before them, such as a report, stays in the chat.
    pub fn clarification(text: &str) -> Option<Self> {
        let text = text
            .trim()
            .replace("\r\n", "\n")
            .replace("?\n\n1. ", "?\n1. ");
        let mut lines = text.lines().peekable();
        let mut spaced = String::new();
        while let Some(line) = lines.next() {
            if line.trim().ends_with('?') && lines.peek().is_some_and(|l| l.starts_with("1. ")) {
                spaced.push('\n');
            }
            spaced.push_str(line);
            spaced.push('\n');
        }
        let blocks: Vec<_> = spaced
            .split("\n\n")
            .map(str::trim)
            .filter(|block| !block.is_empty())
            .collect();
        let start = blocks.iter().position(|b| b.contains(" (Recommended)"))?;
        Self::questions(&blocks[start..])
    }

    fn questions(blocks: &[&str]) -> Option<Self> {
        let mut group = Questions::default();
        for block in blocks {
            let mut lines = block.lines().map(str::trim);
            let title = lines.next()?;
            if !title.ends_with('?') || title.starts_with(['/', '!']) || group.pending.len() >= 5 {
                return None;
            }
            let mut labels = vec![];
            for (i, line) in lines.enumerate() {
                let raw = line.strip_prefix(&format!("{}. ", i + 1))?;
                if raw.ends_with(" (Recommended)") != (i == 0) {
                    return None;
                }
                let label = raw.trim_end_matches(" (Recommended)").trim().to_owned();
                if label.is_empty() || labels.contains(&label) || labels.len() >= 8 {
                    return None;
                }
                labels.push(label);
            }
            if labels.len() < 3 {
                return None;
            }
            labels.push("Describe what you want instead…".into());
            group.pending.push_back((title.to_owned(), labels));
        }
        let (title, labels) = group.pending.pop_front()?;
        let mut picker = Self::list(labels);
        picker.title = title;
        picker.questions = Some(Box::new(group));
        Some(picker)
    }

    pub fn type_answer(&mut self, text: &str) -> bool {
        let Some(group) = &mut self.questions else {
            return false;
        };
        self.selected = self.choices.len() - 1;
        group.custom.extend(
            text.chars()
                .filter(|c| !c.is_control())
                .take(1000usize.saturating_sub(group.custom.chars().count())),
        );
        true
    }

    pub fn advance(&mut self, answer: String) -> Option<String> {
        let group = self.questions.as_mut()?;
        group.answers.push((self.title.clone(), answer));
        if let Some((title, choices)) = group.pending.pop_front() {
            self.title = title;
            self.choices = choices;
            self.selected = 0;
            self.size = (0, 0);
            group.custom.clear();
            self.hit.clear();
            return None;
        }
        Some(reply(&group.answers))
    }

    pub fn request(event: &Value) -> Self {
        let choices = event["choices"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|s| s.as_str().map(str::to_owned))
            .collect();
        let mut p = Self::list(choices);
        p.id = Some(event["id"].clone());
        p.approval = field(event, "type") == "approval";
        p.title = clean(field(event, "text")).replace('\t', "    ");
        p.deny = p.choices.iter().position(|s| {
            matches!(
                s.to_ascii_lowercase().as_str(),
                "n" | "no" | "deny" | "reject" | "cancel" | "decline"
            )
        });
        p.selected = if p.approval {
            p.deny.unwrap_or(p.choices.len())
        } else {
            (event["selected"].as_u64().unwrap_or(0) as usize)
                .min(p.choices.len().saturating_sub(1))
        };
        p
    }
    pub fn approval(&self) -> bool {
        self.approval
    }

    fn label(&self, n: usize) -> String {
        let value = clean(&self.choices[n]);
        if !self.approval {
            return value;
        }
        if Some(n) == self.deny {
            return "[N] Deny".into();
        }
        match value.to_ascii_lowercase().as_str() {
            "y" | "yes" | "once" | "allow" | "allow once" => "[Y] Allow once".into(),
            "a" | "always" | "session" | "allow for this session" => {
                "[A] Allow for this session".into()
            }
            _ => format!("[{}] {value}", n + 1),
        }
    }

    /// The folder question as Claude Code lays it out: from the top, with the safe answer selected.
    /// Too small a window gets the usual menu.
    fn folder_screen(&mut self, w: usize, h: usize) -> Option<Vec<Row>> {
        let (first, about) = self.title.split_once('\n')?;
        let path = first.strip_prefix("Trust folder ")?.strip_suffix('?')?;
        if !self.first || !self.approval || w < 30 {
            return None;
        }
        let mut rows = vec![Row::default(), Row::new(&"─".repeat(w), Ink::Warn)];
        rows.push(Row::new(" Trust this folder?", Ink::Caution));
        rows.push(Row::default());
        let mut line = Row::default();
        for part in path.split_inclusive(['/', '\\']) {
            if line.width + cells(part) >= w && line.width > 0 {
                rows.extend(line.wrap(w - 1, " ", Ink::Bold));
                line = Row::default();
            }
            line.push(part, Ink::Bold);
        }
        rows.extend(line.wrap(w - 1, " ", Ink::Bold));
        rows.push(Row::default());
        for text in about.lines() {
            rows.extend(Row::new(text, Ink::Plain).wrap(w - 1, " ", Ink::Plain));
        }
        rows.push(Row::default());
        let mut hit = vec![];
        for i in 0..self.choices.len() {
            let label = if Some(i) == self.deny {
                "No, exit".into()
            } else if self.choices[i] == "Trust this folder" {
                "Yes, I trust this folder".into()
            } else {
                clean(&self.choices[i])
            };
            hit.push((rows.len(), i));
            rows.push(item(&label, "", w, i == self.selected));
        }
        rows.push(Row::default());
        rows.push(Row::new(" enter to confirm · esc to cancel", Ink::Muted));
        if rows.len() > h || cells(" enter to confirm · esc to cancel") > w {
            return None;
        }
        self.hit = hit;
        self.offset = 0;
        self.room = self.wrapped.len();
        rows.resize(h, Row::default());
        Some(rows)
    }

    fn visible_label(&self, index: usize) -> String {
        if let Some(group) = &self.questions
            && index + 1 == self.choices.len()
            && !group.custom.is_empty()
        {
            return clean(&group.custom);
        }
        let label = self.label(index);
        if self.approval && cells(&label) + 3 > self.size.0 {
            match label.as_str() {
                "[Y] Allow once" => return "[Y] Once".into(),
                "[A] Allow for this session" => return "[A] Session".into(),
                _ => {}
            }
        }
        label
    }

    fn answer(&self, index: Option<usize>) -> Action {
        if let Some(group) = &self.questions {
            let Some(i) = index else { return Action::Close };
            if !group.custom.trim().is_empty() {
                return Action::Answer(group.custom.trim().to_owned());
            }
            return if i + 1 == self.choices.len() {
                Action::Stay
            } else {
                Action::Answer(self.choices[i].clone())
            };
        }
        if let Some(id) = &self.id {
            let choice = index.and_then(|i| self.choices.get(i));
            let kind = if self.approval { "approval" } else { "choice" };
            Action::Reply(json!({"type":kind,"id":id,"choice":choice}))
        } else {
            Action::Close
        }
    }
    pub fn decline(&self) -> Action {
        self.answer(self.deny.filter(|_| self.approval))
    }

    pub fn plain(&self) -> Vec<String> {
        let mut body = vec![self.title.clone()];
        for i in 0..self.choices.len() {
            body.push(format!("  {}. {}", i + 1, self.label(i)));
        }
        body
    }
    pub fn number(&self, n: usize) -> Action {
        if n == 0 || n > self.choices.len() {
            self.decline()
        } else {
            self.answer(Some(n - 1))
        }
    }
    pub fn required_rows(&mut self, w: usize) -> usize {
        if self.size.0 != w {
            self.size = (w, 0);
            self.offset = 0;
            self.wrapped.clear();
            for (i, line) in self.title.split('\n').enumerate() {
                let ink = if i == 0 { Ink::Bold } else { diff_ink(line) };
                let mut body = Row::default();
                if self.approval
                    && i == 0
                    && let Some(path) = line.strip_prefix("Trust folder ")
                {
                    body.push("Trust folder ", ink);
                    for part in path.split_inclusive(['/', '\\']) {
                        // Give the normal word wrapper a break at each path separator.
                        if body.width + cells(part) > w.saturating_sub(2) && body.width > 0 {
                            self.wrapped.extend(body.wrap(w, "  ", ink));
                            body = Row::default();
                        }
                        body.push(part, ink);
                    }
                } else {
                    body.push(line, ink);
                }
                self.wrapped.extend(body.wrap(w, "  ", ink));
            }
        }
        self.wrapped.len() + self.choices.len() + 1
    }

    pub fn draw(&mut self, w: usize, h: usize) -> Vec<Row> {
        self.hit.clear();
        self.required_rows(w);
        if self.size != (w, h) {
            self.offset = 0;
            self.size = (w, h);
        }
        if let Some(rows) = self.folder_screen(w, h) {
            return rows;
        }
        if self.approval && h <= 2 {
            self.room = 0;
            let mut rows = vec![];
            if h == 2
                && let Some(line) = self.wrapped.first()
            {
                rows.push(line.clone());
            }
            if h > 0 {
                rows.push(if self.deny == Some(self.selected) {
                    item("[N] Deny", "", w, true)
                } else {
                    hints("ESC cancel · enlarge to review", w)
                });
            }
            return rows;
        }
        let footer = usize::from(h >= 3);
        let space = h.saturating_sub(footer);
        let count = self.choices.len().max(1);
        let review = if self.approval { 2 } else { 1 };
        self.room = space
            .saturating_sub(count)
            .max(review)
            .min(space.saturating_sub(1))
            .min(self.wrapped.len());
        self.offset = self.offset.min(self.wrapped.len() - self.room);
        let mut rows = self.wrapped[self.offset..self.offset + self.room].to_vec();
        let visible = space - self.room;
        // The stored choice remains intact. When a title is clipped, keep its
        // identifying suffix on the first line and wrap metadata below it.
        let resume = !self.approval && self.title == "Resume";
        let per_item = if resume && self.choices.iter().any(|s| cells(s) + 3 > w) {
            if w >= 55 { 2 } else { 3 }
        } else {
            1
        };
        let per_item = per_item.min(visible.max(1));
        let visible = visible / per_item;

        let start = (self.selected + 1)
            .saturating_sub(visible)
            .min(count.saturating_sub(visible));
        for i in start..(start + visible).min(self.choices.len()) {
            let label = self.visible_label(i);
            if resume
                && cells(&label) + 3 > w
                && let Some((title, rest)) = label.rsplit_once(" · #")
                && let Some((id, metadata)) = rest.split_once(" · ")
            {
                let hint = if cells(id) + 4 > w
                    && id.bytes().all(|b| b.is_ascii_hexdigit())
                    && id.len() > 8
                {
                    format!("{} #{}…{}", i + 1, &id[..4], &id[id.len() - 4..])
                } else {
                    format!("#{id}")
                };
                let name = fit(title, w.saturating_sub(cells(&hint) + 4));
                let lead = if name.is_empty() {
                    hint
                } else {
                    format!("{name} {hint}")
                };
                self.hit.push((rows.len(), i));
                rows.push(item(&lead, "", w, i == self.selected));
                if per_item > 1 {
                    for line in metadata.splitn(per_item - 1, " · ") {
                        self.hit.push((rows.len(), i));
                        let compact = if cells(line) + 3 > w {
                            line.replace("Conversation ", "Chat ")
                        } else {
                            line.to_owned()
                        };
                        rows.push(Row::new(&fit(&format!("   {compact}"), w), Ink::Muted));
                    }
                }
                continue;
            }
            self.hit.push((rows.len(), i));
            rows.push(item(
                &label,
                if i == 0 && self.questions.is_some() {
                    "(Recommended)"
                } else if Some(i) == self.current {
                    "Current"
                } else {
                    ""
                },
                w,
                i == self.selected,
            ));
        }
        if self.choices.is_empty() && visible > 0 {
            rows.push(Row::new(&fit("  ESC to cancel", w), Ink::Warn));
        }
        if footer > 0 {
            let keys = if self.approval && self.offset + self.room < self.wrapped.len() {
                let progress = format!("{}/{}", self.offset + self.room, self.wrapped.len());
                [
                    format!("PGUP/PGDN review {progress}  ESC deny"),
                    format!("PGDN review {progress} ESC"),
                    format!("PGDN {progress} ESC"),
                    format!("ESC {progress}"),
                ]
                .into_iter()
                .find(|s| cells(s) <= w)
                .unwrap_or_else(|| "ESC".into())
            } else if self.approval {
                let progress = if self.offset > 0 {
                    format!("PGUP {}/{}  ", self.wrapped.len(), self.wrapped.len())
                } else {
                    String::new()
                };
                [
                    format!("{progress}↑↓ move  ENTER confirm  ESC deny"),
                    format!("{progress}↑↓ ENTER ESC"),
                    "↑↓ ENTER confirm ESC".into(),
                    "↑↓ ENTER ESC".into(),
                    "ENTER ESC".into(),
                    "ESC".into(),
                ]
                .into_iter()
                .find(|s| cells(s) <= w)
                .unwrap_or_default()
            } else if self.room < self.wrapped.len() {
                let progress = format!("{}/{}", self.offset + self.room, self.wrapped.len());
                [
                    format!("PGUP/PGDN review {progress}  ↑↓ move  ENTER select  ESC cancel"),
                    format!("PGUP/PGDN {progress}  ↑↓ ENTER ESC"),
                    format!("PGDN {progress} ESC"),
                    format!("ESC {progress}"),
                ]
                .into_iter()
                .find(|s| cells(s) <= w)
                .unwrap_or_else(|| "ESC".into())
            } else {
                [
                    "↑↓ move  ENTER select  ESC cancel",
                    "↑↓ ENTER select ESC",
                    "↑↓ ENTER ESC",
                    "ENTER ESC",
                    "ESC",
                ]
                .into_iter()
                .find(|s| cells(s) <= w)
                .unwrap_or("ESC")
                .into()
            };
            rows.push(hints(&keys, w));
        }
        rows
    }
    pub fn key(&mut self, key: KeyEvent) -> Action {
        if cancel(key) || key.code == K::Left {
            return self.decline();
        }
        if !key.modifiers.difference(M::SHIFT).is_empty() {
            return Action::Stay;
        }
        let n = self.choices.len();
        if n == 0 {
            return Action::Stay;
        }
        if let Some(group) = &mut self.questions {
            match key.code {
                K::Char(ch) => {
                    self.type_answer(&ch.to_string());
                    return Action::Stay;
                }
                K::Backspace => {
                    group.custom.pop();
                    return Action::Stay;
                }
                K::Up | K::Down => group.custom.clear(),
                _ => {}
            }
        }
        match key.code {
            K::Up | K::Char('k') => self.selected = (self.selected.min(n) + n - 1) % n,
            K::Down | K::Char('j') => {
                self.selected = if self.selected < n {
                    (self.selected + 1) % n
                } else {
                    0
                }
            }
            K::Home if !self.approval => self.selected = 0,
            K::End if !self.approval => self.selected = n - 1,
            K::PageUp | K::PageDown if !self.approval && self.room == self.wrapped.len() => {
                let step = match (self.hit.first(), self.hit.last()) {
                    (Some((_, first)), Some((_, last))) => (last - first).max(1),
                    _ => 1,
                };
                self.selected = if key.code == K::PageUp {
                    self.selected.saturating_sub(step)
                } else {
                    (self.selected + step).min(n - 1)
                };
            }
            K::PageUp => self.offset = self.offset.saturating_sub(self.room),
            K::PageDown => {
                self.offset = (self.offset + self.room).min(self.wrapped.len() - self.room)
            }
            K::Enter if key.modifiers.is_empty() && key.kind == KeyEventKind::Press => {
                if self.selected >= n {
                    return self.decline();
                }
                if !self.approval
                    || self.deny == Some(self.selected)
                    || (self.room > 0
                        && self.offset + self.room >= self.wrapped.len()
                        && !self.title.trim().is_empty()
                        && self.size.0 >= cells(&self.visible_label(self.selected)) + 3
                        && self.hit.iter().any(|&(_, i)| i == self.selected))
                {
                    return self.answer(Some(self.selected));
                }
            }
            K::Char(c) => {
                let digit = c
                    .to_digit(10)
                    .and_then(|i| i.checked_sub(1))
                    .map(|i| i as usize);
                let hotkey = format!("[{}]", c.to_ascii_uppercase());
                let found = digit
                    .filter(|&n0| n0 < n)
                    .or_else(|| (0..n).find(|&i| self.label(i).starts_with(&hotkey)));
                if let Some(index) = found {
                    self.selected = index;
                } else if self.approval {
                    self.selected = self.deny.unwrap_or(n);
                }
            }
            _ => {}
        }
        Action::Stay
    }
}

const TABS: [&str; 3] = ["Status", "Config", "Usage"];
/// Settings without a slash command. Typed text cannot start with this.
pub(crate) const SETTING: &str = "set:";
const SETTINGS: [(&str, &str, &str); 9] = [
    ("Thinking effort", "effort", "/effort"),
    ("Wake listening", "voice", "/wake"),
    ("Model", "model", "/model"),
    ("Time format", "time_format", "set:time_format"),
    ("Number format", "number_format", "set:number_format"),
    ("Enter while working", "while_working", "set:while_working"),
    ("Spotify", "spotify", "/spotify"),
    ("Session status", "", "/status"),
    ("Usage", "", "/usage"),
];

pub(crate) struct Config {
    pub tab: usize,
    heading: bool,
    searching: bool,
    query: String,
    selected: usize,
    editing: Option<(usize, usize)>,
    room: usize,
    last: usize,
    pub hit: Vec<(usize, usize)>,
    requested: [bool; 3],
}

impl Config {
    pub fn new(tab: usize) -> Self {
        let mut requested = [false; 3];
        requested[tab] = true;
        Self {
            tab,
            heading: true,
            searching: false,
            query: String::new(),
            selected: 0,
            editing: None,
            room: 0,
            last: 0,
            hit: vec![],
            requested,
        }
    }
    fn open(&mut self, tab: usize, refresh: bool) -> Action {
        self.tab = tab;
        self.heading = true;
        self.editing = None;
        self.selected = 0;
        self.searching = tab == 1 && !self.query.is_empty();
        if tab != 1 && (!self.requested[tab] || refresh) {
            self.requested[tab] = true;
            Action::Fetch(if tab == 0 { "/status" } else { "/usage" })
        } else {
            Action::Stay
        }
    }

    fn matches(&self) -> Vec<usize> {
        let q = self.query.to_lowercase();
        (0..SETTINGS.len())
            .filter(|&i| SETTINGS[i].0.to_lowercase().contains(&q))
            .collect()
    }

    fn options(&self, data: &Value) -> Vec<(String, String, String)> {
        let Some((i, _)) = self.editing else {
            return self
                .matches()
                .into_iter()
                .map(|i| {
                    let (name, key, command) = SETTINGS[i];
                    if key == "voice" && data["no_voice"] == true {
                        return (name.into(), "off".into(), String::new());
                    }
                    let hint = if key == "spotify" {
                        if data["spotify_linked"] == true {
                            "linked"
                        } else {
                            "status"
                        }
                    } else {
                        field(data, key)
                    };
                    (
                        name.into(),
                        format!("{} ›", if hint.is_empty() { "view" } else { hint }),
                        command.into(),
                    )
                })
                .collect();
        };
        let (_, key, command) = SETTINGS[i];
        let now = jiff::Zoned::now();
        let choices = match key {
            "effort" => vec![
                ("none", "none"),
                ("low", "low"),
                ("medium", "medium"),
                ("high", "high"),
            ],
            "voice" if data["no_voice"] == true => vec![],
            "voice" => vec![("off", "Off"), ("on", "On")],
            "time_format" => vec![("12h", "12-hour"), ("24h", "24-hour")],
            "number_format" => vec![
                ("comma", "Comma (1,234.5)"),
                ("dot", "Dot (1.234,5)"),
                ("none", "None (1234.5)"),
            ],
            "while_working" => vec![
                ("steer", "Steer this turn"),
                ("queue", "Queue for the next turn"),
            ],
            "spotify" if data["spotify_linked"] == true => vec![
                ("status", "Check connection"),
                ("logout", "Disconnect Spotify"),
            ],
            "spotify" => vec![("status", "Check connection"), ("login", "Connect Spotify")],
            _ => vec![],
        };
        choices
            .into_iter()
            .map(|(value, label)| {
                let label = if key == "time_format" {
                    format!("{label} ({})", clock(now.hour(), now.minute(), value))
                } else {
                    label.into()
                };
                (
                    label,
                    if field(data, key) == value
                        || (key == "voice"
                            && value == "on"
                            && !matches!(field(data, key), "" | "disabled" | "off"))
                    {
                        "Current".into()
                    } else {
                        String::new()
                    },
                    format!("{command} {value}"),
                )
            })
            .collect()
    }
    pub fn plain(&self, data: &Value) -> Vec<String> {
        self.options(data)
            .iter()
            .enumerate()
            .map(|(i, (name, hint, _))| format!("  {}. {name}  {}", i + 1, clean(hint)))
            .collect()
    }
    pub fn number(&mut self, n: usize, data: &Value) -> Action {
        if n == 0 || n > self.options(data).len() {
            return Action::Close;
        }
        self.heading = false;
        self.selected = n - 1;
        self.activate(data)
    }
    pub fn select(&mut self, index: usize) {
        self.heading = false;
        self.selected = index;
    }
    fn activate(&mut self, data: &Value) -> Action {
        if self.heading {
            self.heading = false;
            return Action::Stay;
        }
        if self.tab != 1 {
            return Action::Stay;
        }
        if let Some((_, _, cmd)) = self.options(data).get(self.selected) {
            match cmd.as_str() {
                "" => return Action::Stay,
                "/usage" => return self.open(2, false),
                "/status" => return self.open(0, false),
                "/effort" | "set:time_format" | "set:number_format" | "/wake"
                | "set:while_working" | "/spotify" => {
                    self.editing = Some((self.matches()[self.selected], self.selected));
                    self.selected = self
                        .options(data)
                        .iter()
                        .position(|(_, v, _)| v == "Current")
                        .unwrap_or(0);
                }
                _ => return Action::Submit(cmd.clone()),
            }
        }
        Action::Stay
    }
    pub fn key(&mut self, key: KeyEvent, data: &Value) -> Action {
        if cancel(key) {
            if key.code != K::Esc {
                return Action::Close;
            }
            if let Some((_, parent)) = self.editing.take() {
                self.selected = parent;
            } else if self.searching {
                self.query.clear();
                self.selected = 0;
                self.searching = false;
            } else {
                return Action::Close;
            }
            return Action::Stay;
        }
        if self.searching
            && self.editing.is_none()
            && key.modifiers == M::CONTROL
            && key.code == K::Char('u')
        {
            self.query.clear();
            self.selected = 0;
            return Action::Stay;
        }
        if !key.modifiers.difference(M::SHIFT).is_empty() {
            return Action::Stay;
        }
        let config = self.tab == 1;

        let step = self.room.saturating_sub(1).max(1);
        match key.code {
            K::Left | K::Right if self.heading || !config => {
                return self.open(
                    (self.tab + if key.code == K::Left { 2 } else { 1 }) % 3,
                    false,
                );
            }
            K::Left => {
                if let Some((_, parent)) = self.editing.take() {
                    self.selected = parent;
                } else {
                    self.heading = true;
                }
            }
            K::Right if self.editing.is_none() => return self.activate(data),
            K::Enter if key.modifiers.is_empty() => return self.activate(data),
            K::Down if self.heading => self.heading = false,
            K::Down => {
                self.selected = if config && self.selected == self.last {
                    0
                } else {
                    (self.selected + 1).min(self.last)
                }
            }
            K::Up if self.selected == 0 && self.editing.is_none() => self.heading = true,
            K::Up if !self.heading => {
                self.selected = self.selected.checked_sub(1).unwrap_or(self.last)
            }
            K::Home | K::End | K::PageUp | K::PageDown => {
                self.heading = false;
                self.selected = match key.code {
                    K::Home => 0,
                    K::End => self.last,
                    K::PageUp => self.selected.saturating_sub(step),
                    _ => (self.selected + step).min(self.last),
                };
            }
            K::Char('r' | 'R') if !config => return self.open(self.tab, true),
            K::Char('/') if !self.searching && self.editing.is_none() && config => {
                self.searching = true;
                self.heading = false;
            }
            K::Backspace | K::Char(_) if self.searching && self.editing.is_none() => {
                if let K::Char(c) = key.code {
                    if !c.is_control() {
                        self.query.push(c);
                    }
                } else {
                    if let Some((end, _)) = self.query.grapheme_indices(true).next_back() {
                        self.query.truncate(end);
                    }
                }
                self.heading = false;
                self.selected = 0;
            }
            _ => {}
        }
        Action::Stay
    }

    pub fn draw(&mut self, data: &Value, w: usize, h: usize) -> Vec<Row> {
        self.hit.clear();
        let mut rows = vec![];
        let search =
            self.tab == 1 && self.editing.is_none() && (h >= 4 || (self.searching && h >= 3));
        if h >= 3 && !(h == 3 && (search || self.editing.is_some())) {
            let mut header = Row::new(if w >= 42 { "   " } else { "" }, Ink::Plain);
            let focus = if self.heading { "❯ " } else { "" };
            for (i, name) in TABS.iter().enumerate() {
                if i > 0 {
                    header.push(if w >= 42 { "    " } else { "  " }, Ink::Plain);
                }
                if i == self.tab {
                    header.push(
                        &format!("{focus}{name}"),
                        if self.heading {
                            Ink::Active
                        } else {
                            Ink::Selected
                        },
                    );
                } else {
                    header.push(name, Ink::Muted);
                }
            }
            if header.width > w {
                header = Row::new(&fit(&format!("{focus}{}", TABS[self.tab]), w), Ink::Active);
            }
            rows.push(header);
            if h >= 18 {
                rows.push(Row::default());
            }
        }
        if search {
            let edge = if self.searching {
                Ink::Cyan
            } else {
                Ink::Muted
            };
            let size = w.min(40);
            let lead = if w >= 42 { "  " } else { "" };
            let query = if self.searching {
                let room = size.saturating_sub(7);
                if cells(&self.query) > room {
                    let mut left = room.saturating_sub(1);
                    let mut start = self.query.len();
                    for (i, g) in self.query.grapheme_indices(true).rev() {
                        let Some(rest) = left.checked_sub(cells(g)) else {
                            break;
                        };
                        left = rest;
                        start = i;
                    }
                    format!("…{}▏", &self.query[start..])
                } else {
                    format!("{}▏", self.query)
                }
            } else {
                fit("Search settings", size.saturating_sub(6))
            };
            let pad = " ".repeat(size.saturating_sub(cells(&query) + 6));
            let bar = "─".repeat(size.saturating_sub(2));
            if h >= 7 {
                rows.push(Row::new(&fit(&format!("{lead}╭{bar}╮"), w), edge));
            }
            rows.push(Row::new(
                &fit(&format!("{lead}│ / {query}{pad} │"), w),
                edge,
            ));
            if h >= 7 {
                rows.push(Row::new(&fit(&format!("{lead}╰{bar}╯"), w), edge));
            }
        } else if let Some((i, _)) = self.editing
            && h >= 3
        {
            let (name, key, _) = SETTINGS[i];
            let current = field(data, key);
            let heading = if current.is_empty() {
                name.to_owned()
            } else {
                format!("{name} · {current}")
            };
            rows.push(Row::new(&fit(&format!("  {heading}"), w), Ink::Bold));
        }
        if h >= 18 && (search || self.editing.is_some()) {
            rows.push(Row::default());
        }
        self.room = h.saturating_sub(rows.len() + usize::from(h >= 2));
        let mut metrics = None;
        if self.tab == 1 {
            let entries = self.options(data);
            self.last = entries.len().saturating_sub(1);
            self.selected = self.selected.min(self.last);
            let start = (self.selected + 1).saturating_sub(self.room);
            for (i, (label, hint, command)) in
                entries.iter().enumerate().skip(start).take(self.room)
            {
                if !command.is_empty() {
                    self.hit.push((rows.len(), i));
                }
                let size = if self.editing.is_none() && w >= 44 {
                    (30 + cells(hint)).min(w)
                } else {
                    w
                };
                rows.push(item(label, hint, size, !self.heading && self.selected == i));
            }
            if entries.is_empty() && self.room > 0 {
                rows.push(Row::new(&fit("No matches", w), Ink::Muted));
            }
        } else if self.tab == 2 && data["usage"].is_object() && !data["usage_text"].is_string() {
            let (page, visible, total) =
                crate::status::usage_page(data, w, self.room, self.selected);
            self.last = total - 1;
            self.selected = self.selected.min(self.last);
            self.room = visible;
            metrics = Some(total);
            rows.extend(page);
        } else {
            let body = crate::status::panel(data, self.tab, w);
            self.last = body.len().saturating_sub(self.room);
            self.selected = self.selected.min(self.last);
            rows.extend(body.into_iter().skip(self.selected).take(self.room));
        }
        if h >= 2 {
            let compact = |label: &'static str, keys| if cells(label) <= w { label } else { keys };
            let (keys, short) = if self.tab != 1 {
                ("←→ section  ↑↓ scroll  R refresh  ESC close", "←→ ↑↓ R ESC")
            } else if self.editing.is_some() {
                ("↑↓ move  ENTER select  ← back  ESC back", "↑↓ ENTER ← ESC")
            } else if self.heading {
                (
                    "←→ section  ↓ items  / search  ESC close",
                    compact("←→ tabs  ↓ items  / search  ESC", "←→ ↓ / ESC"),
                )
            } else if self.searching {
                ("ESC clear  ↑↓ move  ENTER select", "↑↓ ENTER ESC")
            } else {
                (
                    "↑↓ move  → open  / search  ESC close",
                    compact("↑↓ move  → open  / search  ESC", "↑↓ → / ESC"),
                )
            };
            let mut range = String::new();
            if self.tab != 1 && self.last > 0 && metrics != Some(self.room) {
                range = format!(
                    "  {}-{}/{}",
                    self.selected + 1,
                    self.selected + self.room,
                    metrics.unwrap_or(self.last + self.room)
                );
                if cells(short) + range.len() > w {
                    range.clear();
                }
            }
            let keys = if cells(keys) + range.len() <= w {
                keys
            } else {
                short
            };
            if rows.len() + 1 < h {
                rows.push(Row::default());
            }
            let spaced = format!("  {}{range}", keys.replace("  ", " · "));
            let label = if cells(&spaced) <= w {
                spaced
            } else {
                format!("{keys}{range}")
            };
            rows.push(hints(&label, w));
            if h >= 18 && rows.len() < h {
                rows.push(Row::default());
            }
        }
        rows
    }
}
