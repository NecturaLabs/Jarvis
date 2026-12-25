//! The core owns dispatch. A selection stays bound to its ID as snapshots arrive.
use super::*;
use crate::text::{Ink, Row, cells, fit};

pub(super) struct Pending {
    pub id: String,
    pub steer: bool,
    pub kind: String,
    pub draft: Draft,
}

#[derive(Default)]
pub(super) struct Queue {
    pub items: Vec<Pending>,
    serial: u64,
    /// Left the queue without word yet of whether Jarvis read them.
    pub left: Vec<Pending>,
    selected: Option<String>,
    jobs: Vec<(String, String)>,
}

impl App {
    pub(super) fn job(&mut self, event: &Value) {
        let id = field(event, "id");
        if id.is_empty() || event["session_id"] != self.data["session_id"] {
            return;
        }
        let jobs = &mut self.pending.jobs;
        let index = jobs.iter().position(|j| j.0 == id);
        let state = field(event, "state");
        match state {
            "running" if index.is_none() => {
                let name = masked(field(event, "name")).replace(['\n', '\t'], " ");
                jobs.push((id.into(), name));
            }
            "completed" | "failed" | "cancelled" | "timeout" | "unverified" => {
                if let Some(i) = index {
                    let (_, name) = jobs.remove(i);
                    let role = if matches!(state, "failed" | "timeout" | "unverified") {
                        Role::Notice
                    } else {
                        Role::Info
                    };
                    self.history
                        .push(role, &format!("Background · {name} · {state}"));
                }
            }
            _ => {}
        }
    }

    pub(super) fn enqueue(&mut self, draft: Draft, route: &str, front: bool) -> String {
        let text = draft.expand();
        let kind = match text.split_whitespace().next() {
            Some("/compact") => "compact",
            Some(cmd) if cmd.starts_with(['/', '!']) => "command",
            _ => "message",
        };
        self.pending.serial += 1;
        let id = format!("ui-{}", self.pending.serial);
        let mut event = json!({"type":route,"id":id,"session_id":self.data["session_id"],"text":text,"kind":kind});
        if front {
            event["front"] = json!(true);
        }
        self.send(event);
        let items = &mut self.pending.items;
        let steer = route == "steer";
        let at = if front {
            0
        } else if steer {
            items.partition_point(|p| p.steer)
        } else {
            items.len()
        };
        items.insert(
            at,
            Pending {
                id: id.clone(),
                steer,
                kind: kind.into(),
                draft,
            },
        );
        id
    }

    pub(super) fn snapshot(&mut self, event: &Value) {
        let Some(rows) = event["items"].as_array() else {
            return;
        };
        let mut items = vec![];
        for item in rows {
            let id = field(item, "id");
            if id.is_empty()
                || item["session_id"].is_string() && item["session_id"] != self.data["session_id"]
            {
                continue;
            }
            let mut draft = Draft::default();
            draft.paste(field(item, "text"), &mut self.pastes);
            if let Some(old) = self
                .pending
                .items
                .iter()
                .find(|p| p.id == id && p.draft.expand() == draft.expand())
            {
                draft = old.draft.clone();
            }
            items.push(Pending {
                id: id.into(),
                steer: item["type"] == "steer",
                kind: field(item, "kind").into(),
                draft,
            });
        }
        // The shorter queue arrives before the event that says what was read.
        let before = std::mem::replace(&mut self.pending.items, items);
        let queue = &mut self.pending;
        for old in before {
            if queue.items.iter().all(|p| p.id != old.id) {
                queue.left.push(old);
            }
        }
        let extra = queue.left.len().saturating_sub(16);
        queue.left.drain(..extra);
    }

    pub(super) fn clear_pending(&mut self) {
        self.pending.items.clear();
        self.pending.left.clear();
        self.pending.jobs.clear();
        self.pending.selected = None;
    }

    /// Move what waits back into the message box, to edit, send again or clear. Commands run
    /// on their own, so one comes back alone and only into an empty box.
    pub(super) fn take_back(&mut self) -> bool {
        let messages = self.pending.items.iter().any(|p| p.kind == "message");
        let taken: Vec<_> = if messages {
            let items = std::mem::take(&mut self.pending.items);
            let (taken, rest) = items.into_iter().partition(|p| p.kind == "message");
            self.pending.items = rest;
            taken
        } else if self.draft.text.is_empty() {
            self.pending.items.pop().into_iter().collect()
        } else {
            vec![]
        };
        for item in taken.iter().rev() {
            self.draft.precede(item.draft.clone());
        }
        if !messages && !taken.is_empty() {
            self.draft.move_to(self.draft.text.len(), false);
        }
        for item in &taken {
            self.send(json!({"type":"recall","id":item.id,"session_id":self.data["session_id"]}));
        }
        if taken.is_empty() {
            return false;
        }
        // Jarvis may have read one just before. Its acceptance then finds it here.
        self.pending.left.extend(taken);
        self.edited();
        // The box holds a waiting command, not one being typed.
        self.suggestions.clear();
        true
    }

    pub(super) fn prioritize(&mut self, id: &str) {
        self.send(json!({"type":"send_now","id":id,"session_id":self.data["session_id"]}));
    }

    /// Ctrl+P picks a command in the background to stop.
    pub(super) fn queue_key(&mut self, key: KeyEvent) -> bool {
        let jobs = &self.pending.jobs;
        if key.modifiers == M::CONTROL && key.code == K::Char('p') {
            self.pending.selected = match self.pending.selected {
                None => jobs.first().map(|j| j.0.clone()),
                Some(_) => None,
            };
            return true;
        }
        let Some(selected) = self.pending.selected.clone() else {
            return false;
        };
        let Some(i) = jobs.iter().position(|j| j.0 == selected) else {
            self.pending.selected = None;
            return false;
        };
        let len = jobs.len();
        self.pending.selected = match key.code {
            K::Up => Some(jobs[(i + len - 1) % len].0.clone()),
            K::Down => Some(jobs[(i + 1) % len].0.clone()),
            _ => None,
        };
        match key.code {
            K::Up | K::Down | K::Esc => {}
            K::Delete => self.send(
                json!({"type":"job_stop","id":selected,"session_id":self.data["session_id"]}),
            ),
            _ => return false,
        }
        true
    }

    pub(crate) fn queue_rows(&self, width: usize, room: usize) -> Vec<Row> {
        let items = &self.pending.items;
        let total = items.len() + self.pending.jobs.len();
        if total == 0 || room == 0 {
            return vec![];
        }
        let mut rows = vec![];
        let focused = self
            .pending
            .jobs
            .iter()
            .position(|j| Some(&j.0) == self.pending.selected.as_ref())
            .map(|i| i + items.len());
        let hint = if focused.is_some() {
            "↕ · Del stop · Esc back"
        } else if items.is_empty() {
            "Ctrl+P to stop a command"
        } else {
            "Press up to edit queued messages"
        };
        let count = room.saturating_sub(1).min(3);
        let start = (focused.unwrap_or_default() + 1).saturating_sub(count);
        for i in start..total.min(start + count) {
            let selected = focused == Some(i);
            let ink = if selected { Ink::Selected } else { Ink::Muted };
            let Some(p) = items.get(i) else {
                let name = &self.pending.jobs[i - items.len()].1;
                let prefix = if selected { "❯" } else { "·" };
                let line = format!("{prefix} In the background: {name}");
                rows.push(Row::new(&fit(&line, width), ink));
                continue;
            };
            // The message looks as it will in the conversation, dimmed until Jarvis reads it.
            let when = if p.steer {
                "  next step"
            } else {
                "  after this reply"
            };
            let text = masked(&p.draft.text).replace(['\n', '\t'], " ");
            let line = match text.strip_prefix('!') {
                Some(command) => format!("! {}", command.trim_start()),
                None => format!("❯ {text}"),
            };
            let tail = if width >= 48 { when } else { "" };
            let mut row = Row::new(&fit(&line, width - cells(tail)), ink);
            row.push(tail, Ink::Muted);
            row.question = true;
            rows.push(row);
        }
        rows.push(Row::new(&fit(&format!("  {hint}"), width), Ink::Muted));
        rows
    }
}
