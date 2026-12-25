use crate::{
    app::{App, Panel, Status},
    callers,
    draft::{Editor, Point},
    field,
    platform::{self, Local},
    status::{banner, prompt_footer, title_rule},
    text::{Ink, Row, cells, fit},
};
use crossterm::event::{
    KeyCode, KeyEvent, KeyModifiers, MouseButton, MouseEvent, MouseEventKind as Mouse,
};
use std::{
    ops::Range,
    time::{Duration, Instant},
};
use unicode_segmentation::UnicodeSegmentation;

#[derive(Default)]
pub(crate) struct Pointer {
    selection: Option<(Point, Point)>,
    dragging: bool,
    edit: Option<usize>,
    last_click: Option<(usize, Instant)>,
    moved: bool,
}
impl Pointer {
    pub fn clear_history(&mut self) {
        self.selection = None;
        self.dragging = false;
    }
    fn highlight(&self, rows: &mut [Row]) -> String {
        let Some((a, b)) = self.selection else {
            return String::new();
        };
        if a == b && !self.moved {
            return String::new();
        }
        let ((y0, x0), (y1, x1)) = (a.min(b), a.max(b));
        let mut selected = String::new();
        for (y, row) in rows.iter_mut().enumerate().take(y1 + 1).skip(y0) {
            let from = if y == y0 { x0 } else { 0 };
            let to = if y == y1 { x1 + 1 } else { usize::MAX };
            if y > y0 && !row.code_continuation {
                selected.push('\n');
            }
            selected.push_str(&row.select(from..to));
        }
        selected
    }
}

pub(crate) struct Frame {
    pub rows: Vec<Row>,
    pub cursor: Option<Point>,
    pub history: Range<usize>,
    pub width: usize,
    frame_id: u64,
    jump: Option<(usize, Range<usize>)>,
    editor: Editor,
    pub input: Range<usize>,
    first: usize,
    toggles: Vec<Option<usize>>,
    menu: Range<usize>,
    start: usize,
}

impl App {
    pub fn frame(&mut self, width: usize, height: usize) -> Frame {
        let (w, h) = (width.max(1), height.max(1));
        self.frame_id = self.frame_id.wrapping_add(1);
        let editor = self.draft.layout(w);
        let panel = self.panel.is_some();
        let approval = self.approval();
        let trust = self.awaiting_trust;
        // Callers speak, so there is no box to type into and no line below it.
        let apps = callers::heard(&self.data);
        let top = if !trust && h >= if approval { 15 } else { 12 } {
            4 + usize::from(h >= 20)
        } else {
            0
        };
        let space = h - top;
        let bottom = usize::from(!trust && space >= if panel { 4 } else { 2 });
        // Spend spare space on the inactive composer only after the menu fits.
        let rules = !trust
            && match self.panel.as_mut() {
                Some(Panel::Choice(p)) => space >= p.required_rows(w) + 5,
                Some(Panel::Settings(_)) => space >= 14,
                None => space >= 6,
            };
        let gap_row = rules
            && (panel
                || editor.rows.len() + bottom + 3 < space
                || self.hint.is_some()
                || self.history.away());
        let lines = if apps.is_some() { 1 } else { 2 };
        let available = space - bottom - lines * usize::from(rules) - usize::from(gap_row);
        let count = if apps.is_some() {
            0
        } else if panel || trust {
            usize::from(rules)
        } else {
            editor
                .rows
                .len()
                .min(available.saturating_sub(1).clamp(1, 8))
        };
        let first = (editor.cursor.0 + 1).saturating_sub(count);
        let capacity = available - count;
        let mut start = 0;

        let menu_rows = match self.panel.as_mut() {
            Some(Panel::Choice(p)) => {
                p.first = trust;
                p.draw(w, capacity)
            }
            Some(Panel::Settings(config)) => config.draw(&self.data, w, capacity),
            None => {
                let visible = capacity.min(5).min(self.suggestions.len());
                start = (self.selected + 1).saturating_sub(visible);
                self.suggestions
                    .iter()
                    .enumerate()
                    .skip(start)
                    .take(visible)
                    .map(|(i, (name, hint))| {
                        let active = i == self.selected;
                        let label = format!("{}{}", if active { "❯ " } else { "  " }, name);
                        let mut row = Row::new(
                            &fit(&label, w),
                            if active { Ink::Active } else { Ink::Plain },
                        );
                        let pad = 16usize.saturating_sub(row.width).max(2);
                        if !hint.is_empty() && row.width + pad + cells(hint).min(12) <= w {
                            row.push(&" ".repeat(pad), Ink::Plain);
                            row.push(&fit(hint, w - row.width), Ink::Muted);
                        }
                        row
                    })
                    .collect()
            }
        };
        let room = capacity.saturating_sub(menu_rows.len());
        let thinking = !trust && self.busy.is_some() && !panel && room > 0;
        // Blank lines keep the transcript, the progress line and the menu apart.
        let roomy = room >= 10;
        let progress = if thinking {
            self.progress(w, room / 3)
        } else {
            vec![]
        };
        let above = usize::from(roomy && thinking);
        let below = usize::from(roomy && !menu_rows.is_empty());
        let used = progress.len() + above + below;
        let queue = if panel || trust {
            vec![]
        } else {
            self.queue_rows(w, (room - used).saturating_sub(usize::from(roomy)))
        };
        let apart = usize::from(roomy && !queue.is_empty());
        let history_height = if trust {
            0
        } else {
            room - used - queue.len() - apart
        };
        let page = self
            .history
            .page(w, history_height, field(&self.data, "time_format"));
        let mut rows = if top > 0 {
            banner(&self.data, w)
        } else {
            vec![]
        };
        if top > 0 {
            rows.push(Row::new(&"▁".repeat(w), Ink::Rule));
        }
        // The conversation scrolls below the banner, never against it.
        rows.resize(top, Row::default());
        let history = rows.len()..rows.len() + page.rows.len();
        rows.extend(page.rows);
        rows.resize(top + history_height, Row::default());
        let mut jump = None;
        // The way back down takes a line that is blank anyway, so nothing else moves for it.
        let reading = rules && !panel && self.history.reading();
        let unseen = self.history.unseen();
        let button = |rows: &mut Vec<Row>, jump: &mut Option<_>| {
            let what = match unseen {
                0 => "Jump to bottom".into(),
                1 => "1 new message".into(),
                n => format!("{n} new messages"),
            };
            let label = if w < 30 {
                " Ctrl+End ↓ ".into()
            } else {
                format!(" {what} (Ctrl+End) ↓ ")
            };
            let label = fit(&label, w.saturating_sub(2));
            let pad = (w - cells(&label)) / 2;
            *jump = Some((rows.len(), pad..pad + cells(&label)));
            let mut row = Row::new(&" ".repeat(pad), Ink::Plain);
            row.push(&label, Ink::Button);
            rows.push(row);
        };
        if reading && above > 0 {
            button(&mut rows, &mut jump);
        } else {
            rows.extend(vec![Row::default(); above]);
        }
        rows.extend(progress);
        rows.extend(vec![Row::default(); apart]);
        rows.extend(queue);
        if trust && !panel && room > 0 {
            rows.push(Row::new(&fit("Opening session…", w), Ink::Muted));
        }
        rows.resize(top + room, Row::default());
        let menu = rows.len()..rows.len() + menu_rows.len();
        rows.extend(menu_rows);
        let notice = self.hint.as_ref().map_or("", |v| v.0.as_str());
        let shell = self.shell_mode() && !panel;
        let rule = if shell { Ink::Pink } else { Ink::Rule };
        if rules {
            if gap_row {
                if reading && jump.is_none() {
                    button(&mut rows, &mut jump);
                } else {
                    let mut gap = Row::default();
                    let label = if reading { "" } else { notice };
                    let label = fit(label, w.saturating_sub(2));
                    if !label.is_empty() {
                        let pad = w.saturating_sub(cells(&label) + 2);
                        gap.push(&" ".repeat(pad), Ink::Plain);
                        gap.push(&label, Ink::Active);
                    }
                    rows.push(gap);
                }
            }
            let title = if reading && !notice.is_empty() {
                notice
            } else {
                field(&self.data, "title")
            };
            rows.push(title_rule(title, w, rule));
        }
        let input = rows.len()..rows.len() + count;
        for (index, line) in editor.rows.iter().enumerate().skip(first).take(count) {
            let mut row = line.clone();
            let above = index == first && first > 0;
            let below = index + 1 == first + count && index + 1 < editor.rows.len();
            if w > 2 && (above || below) {
                let arrow = match (above, below) {
                    (true, true) => "↕",
                    (true, _) => "↑",
                    _ => "↓",
                };
                // Replace only the editor gutter. Source and pointer offsets stay intact.
                let mut marked = Row::new(arrow, Ink::Cyan);
                marked.push(" ", Ink::Plain);
                if let Some(span) = row.spans.first_mut() {
                    span.text = span.text.chars().skip(2).collect();
                }
                for span in row.spans {
                    marked.push(&span.text, span.ink);
                }
                row = marked;
            }
            rows.push(row);
        }

        if rules && apps.is_none() {
            rows.push(Row::new(&"─".repeat(w), rule));
        }
        if bottom == 1 && self.renaming && !panel {
            rows.push(crate::menu::hints(
                "Session name  ENTER save  ESC cancel",
                w,
            ));
        } else if let Some(apps) = apps.as_ref().filter(|_| bottom == 1) {
            rows.push(callers::footer(
                apps,
                w,
                self.exiting.is_some(),
                callers::at_work(self),
            ));
        } else if bottom == 1 {
            let label = self
                .busy
                .as_ref()
                .filter(|_| !panel)
                .map(|_| self.follow_label());
            let footer = if !rules && !notice.is_empty() && !panel && label.is_none() {
                Row::new(&fit(notice, w), Ink::Warn)
            } else {
                prompt_footer(
                    &self.data,
                    w,
                    self.exiting.is_some(),
                    label.as_deref(),
                    shell,
                )
            };
            rows.push(footer);
        }
        self.pointer.highlight(&mut rows);
        let cursor =
            (!trust && !panel && apps.is_none() && self.draft.range().is_empty()).then(|| {
                (
                    input.start + editor.cursor.0 - first,
                    editor.cursor.1.min(w - 1),
                )
            });
        debug_assert_eq!(rows.len(), h);
        Frame {
            rows,
            cursor,
            history,
            width: w,
            frame_id: self.frame_id,
            jump,
            editor,
            input,
            first,
            toggles: page.toggles,
            menu,
            start,
        }
    }

    /// What is happening now, with the task list below it when there is room.
    fn progress(&self, w: usize, most: usize) -> Vec<Row> {
        let Some(b) = &self.busy else {
            return vec![];
        };
        // As recorded from Claude Code: a two-second breath that rests at both ends.
        const FRAMES: [&str; 18] = [
            "·", "·", "·", "✢", "✢", "*", "✶", "✻", "✻", "✽", "✽", "✽", "✻", "✻", "✶", "*", "✢",
            "✢",
        ];
        let still = self.data["reduce_motion"] == true || std::env::var_os("NO_COLOR").is_some();
        let icon = if still {
            "·"
        } else {
            FRAMES[(b.start.elapsed().as_millis() * 9 / 1000 % 18) as usize]
        };
        if let Some((reason, at, attempt, limit)) = b.retry.as_ref().filter(|_| !b.cancelled) {
            let left = at.saturating_duration_since(Instant::now());
            let left = left.as_millis().div_ceil(1000);
            let mut line = Row::new(&format!("{icon} {reason}"), Ink::Error);
            line.push(
                &format!(" · retrying in {left}s · attempt {attempt}/{limit}"),
                Ink::Muted,
            );
            return self.tasks(vec![line], w, most);
        }
        let active = self.plan.iter().position(|t| t.status == Status::Active);
        let phase = match (b.phase, active) {
            _ if b.cancelled => "Stopping",
            ("Thinking" | "Working" | "Running a tool", Some(i)) => &self.plan[i].text,
            _ => b.phase,
        };
        let details = format!(
            " ({})",
            crate::figures(&b.details(), field(&self.data, "number_format"))
        );
        let label = format!("{icon} {phase}…");
        // A long task name gives way to the figures.
        let room = w.saturating_sub(cells(&details)).max(w.min(12));
        let mut line = Row::new(&fit(&label, room), Ink::Cyan);
        line.push(&fit(&details, w - line.width), Ink::Muted);
        let mut rows = vec![line];
        if let Some((since, newest)) = b.command.as_ref().filter(|_| most > 1 && !b.cancelled) {
            let waited = since.elapsed().as_secs() >= 5;
            let hint = if waited {
                "Ctrl+B to go on in the background"
            } else {
                ""
            };
            let text = match (newest.is_empty(), waited) {
                (true, _) => hint.to_owned(),
                (false, true) if w >= 80 => {
                    let room = w - 8 - cells(hint);
                    format!("{} · {hint}", fit(newest, room))
                }
                _ => newest.clone(),
            };
            if !text.is_empty() {
                rows.push(Row::new(&fit(&format!("  ⎿  {text}"), w), Ink::Muted));
            }
        }
        let most = most - (rows.len() - 1);
        self.tasks(rows, w, most)
    }

    fn tasks(&self, mut rows: Vec<Row>, w: usize, most: usize) -> Vec<Row> {
        let active = self.plan.iter().position(|t| t.status == Status::Active);
        let most = most.min(8);
        if most < 2 || self.plan.is_empty() {
            return rows;
        }
        let shown = if self.plan.len() <= most {
            0..self.plan.len()
        } else {
            let from = active.unwrap_or(0).saturating_sub(1);
            let from = from.min(self.plan.len() - (most - 1));
            from..from + most - 1
        };
        let hidden = self.plan.len() - shown.len();
        for (i, task) in self.plan[shown].iter().enumerate() {
            let mut row = Row::new(if i == 0 { "  ⎿  " } else { "     " }, Ink::Muted);
            row.push(
                &task.line(),
                match task.status {
                    Status::Done => Ink::Muted,
                    Status::Active => Ink::Bold,
                    Status::Waiting => Ink::Plain,
                },
            );
            rows.push(row);
        }
        if hidden > 0 {
            rows.push(Row::new(&format!("     … +{hidden} more"), Ink::Muted));
        }
        for row in &mut rows {
            if row.width > w {
                row.crop(w - 1);
                row.push("…", Ink::Muted);
            }
        }
        rows
    }

    fn menu_click(&mut self, index: usize) {
        match self.panel.as_mut() {
            Some(Panel::Choice(p)) => {
                if let Some(&(_, i)) = p.hit.iter().find(|(row, _)| *row == index) {
                    p.selected = i;
                }
            }
            Some(Panel::Settings(p)) => {
                if let Some(&(_, i)) = p.hit.iter().find(|(row, _)| *row == index) {
                    p.select(i);
                }
            }
            None => {
                self.selected = index;
                self.complete(true);
            }
        }
    }
    pub fn mouse(&mut self, event: MouseEvent, frame: &Frame) {
        if frame.frame_id != self.frame_id {
            return;
        }
        let point = (event.row as usize, event.column as usize);
        let (y, x) = point;
        if matches!(event.kind, Mouse::ScrollUp | Mouse::ScrollDown) {
            let up = event.kind == Mouse::ScrollUp;
            if self.panel.is_some() {
                let code = match (self.approval(), up) {
                    (true, true) => KeyCode::PageUp,
                    (true, false) => KeyCode::PageDown,
                    (false, true) => KeyCode::Up,
                    (false, false) => KeyCode::Down,
                };
                self.key(
                    KeyEvent::new(code, KeyModifiers::NONE),
                    frame.width,
                    frame.history.len(),
                );
            } else {
                self.pointer.clear_history();
                self.history.scroll(if up { -3 } else { 3 });
            }
            return;
        }
        let down = event.kind == Mouse::Down(MouseButton::Left);
        let up = event.kind == Mouse::Up(MouseButton::Left);
        let drag = event.kind == Mouse::Drag(MouseButton::Left);
        if !down && !up && !drag {
            return;
        }
        if down {
            self.pointer.clear_history();
            self.pointer.edit = None;
            self.pointer.moved = false;
            self.hint = None;
            if frame
                .jump
                .as_ref()
                .is_some_and(|(line, range)| *line == y && range.contains(&x))
            {
                self.history.follow();
                return;
            }
            if frame.menu.contains(&y) {
                self.menu_click(frame.start + y - frame.menu.start);
                return;
            }
        }
        if self.panel.is_some() {
            return;
        }
        if down {
            self.draft.anchor = None;
            if frame.input.contains(&y) {
                let index = frame.editor.hit(frame.first + y - frame.input.start, x);
                self.draft.move_to(index, false);
                self.pointer.edit = Some(index);
            } else if frame.history.contains(&y) {
                self.pointer.dragging = true;
                self.pointer.selection = Some((point, point));
            }
            return;
        }
        if let Some(anchor) = self.pointer.edit {
            let i = if y < frame.input.start {
                0
            } else if y >= frame.input.end {
                self.draft.text.len()
            } else {
                frame.editor.hit(frame.first + y - frame.input.start, x)
            };
            if i != anchor {
                let (l, r) = (anchor.min(i), anchor.max(i));
                let right = r + self.draft.text[r..]
                    .graphemes(true)
                    .next()
                    .map_or(0, str::len);
                self.draft.anchor = Some(if i > anchor { l } else { right });
                self.draft.cursor = if i > anchor { right } else { l };
            } else if up
                && self
                    .pointer
                    .last_click
                    .is_some_and(|(p, t)| p == i && t.elapsed() < Duration::from_millis(450))
            {
                self.draft.word_at(i);
            }
            if up {
                self.pointer.edit = None;
                self.pointer.last_click = Some((i, Instant::now()));
                let selected = &self.draft.text[self.draft.range()];
                if !selected.is_empty() {
                    let text = selected.to_owned();
                    self.tasks.add(move || platform::copy(text));
                }
            }
            return;
        }
        if self.pointer.dragging
            && let Some((start, _)) = self.pointer.selection
        {
            if frame.history.is_empty() {
                self.pointer.clear_history();
                return;
            }
            let point = if y >= frame.history.end {
                (frame.history.end - 1, frame.width - 1)
            } else if y < frame.history.start {
                (frame.history.start, 0)
            } else {
                point
            };
            self.pointer.moved |= drag || start != point;
            self.pointer.selection = Some((start, point));
            if up {
                self.pointer.dragging = false;
                if self.pointer.moved {
                    let selected = self.pointer.highlight(&mut frame.rows.clone());
                    if !selected.trim().is_empty() {
                        self.tasks.add(move || platform::copy(selected));
                    }
                } else {
                    self.pointer.clear_history();
                    if let Some(index) = frame.toggles[y - frame.history.start] {
                        self.history.toggle(Some(index));
                    } else if let Some(addr) = frame.rows[y].link(x) {
                        self.tasks.add(move || {
                            Local::Notice(if platform::launch(&addr) {
                                String::new()
                            } else {
                                "Could not open link".into()
                            })
                        });
                    }
                }
            }
        }
    }
}
