//! The core owns dispatch. A selection stays bound to its ID as snapshots arrive.
use super::*;
use crate::text::{Ink, Row, fit};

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
    selected: Option<String>,
    editing: Option<(String, Draft)>,
}

impl App {
    pub(super) fn enqueue(&mut self, draft: Draft, route: &str, front: bool) -> String {
        let text = draft.expand();
        let kind = match text.split_whitespace().next() {
            Some("/compact") => "compact",
            Some(cmd) if cmd.starts_with('/') => "command",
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
        self.pending.items = items;
    }

    fn restore_draft(&mut self) {
        if let Some((_, draft)) = self.pending.editing.take() {
            self.draft = draft;
            self.edited();
        }
    }

    pub(super) fn clear_pending(&mut self) {
        self.restore_draft();
        self.pending.items.clear();
        self.pending.selected = None;
    }

    pub(super) fn edit_pending(&mut self, i: usize) {
        let item = &self.pending.items[i];
        let saved = std::mem::replace(&mut self.draft, item.draft.clone());
        self.pending.editing = Some((item.id.clone(), saved));
        self.pending.selected = None;
        self.edited();
    }

    pub(super) fn editing(&self) -> bool {
        self.pending.editing.is_some()
    }

    fn save_pending(&mut self, id: String) {
        let Some(item) = self.pending.items.iter().find(|p| p.id == id) else {
            self.say("That item left the queue. Esc returns to your draft.");
            return;
        };
        let text = self.draft.expand();
        let valid = match item.kind.as_str() {
            "compact" => text.split_whitespace().next() == Some("/compact"),
            "command" => {
                text.split_whitespace().next() == item.draft.expand().split_whitespace().next()
            }
            _ => self.can_follow(),
        };
        if !valid || self.draft.has_media() || credential(&text) {
            self.say("Keep the same kind of entry. Esc cancels the edit.");
            return;
        }
        self.send(
            json!({"type":"queue_edit","id":id,"session_id":self.data["session_id"],"text":text}),
        );
        self.restore_draft();
    }

    pub(super) fn prioritize(&mut self, id: &str) {
        self.send(json!({"type":"send_now","id":id,"session_id":self.data["session_id"]}));
    }

    pub(super) fn queue_key(&mut self, key: KeyEvent) -> bool {
        let ctrl = key.modifiers == M::CONTROL;
        if let Some((id, _)) = &self.pending.editing {
            match key.code {
                K::Esc => self.restore_draft(),
                K::Enter if key.modifiers.is_empty() || ctrl => self.save_pending(id.clone()),
                K::Char('s' | 'q') if ctrl => self.save_pending(id.clone()),
                K::BackTab | K::Tab => {}
                K::Char('d' | 'p' | 'x') if ctrl => {}
                _ => return false,
            }
            return true;
        }
        let items = &self.pending.items;
        if ctrl && key.code == K::Char('p') {
            self.pending.selected = if self.pending.selected.is_some() {
                None
            } else {
                items.first().map(|p| p.id.clone())
            };
            return true;
        }
        let Some(id) = self.pending.selected.clone() else {
            return false;
        };
        let Some(i) = items.iter().position(|p| p.id == id) else {
            self.pending.selected = None;
            self.say("That item left the queue.");
            return true;
        };
        self.pending.selected = None;
        match key.code {
            K::Up | K::Down => {
                let next = if key.code == K::Up {
                    i + items.len() - 1
                } else {
                    i + 1
                };
                self.pending.selected = Some(items[next % items.len()].id.clone());
            }
            K::Enter if ctrl => self.prioritize(&id),
            K::Enter if key.modifiers.is_empty() => self.edit_pending(i),
            K::Delete => {
                self.send(json!({"type":"recall","id":id,"session_id":self.data["session_id"]}))
            }
            K::Esc => {}
            _ => return false,
        }
        true
    }

    pub(crate) fn queue_rows(&self, width: usize, room: usize) -> Vec<Row> {
        let items = &self.pending.items;
        if items.is_empty() && !self.editing() || room == 0 {
            return vec![];
        }
        let mut rows = vec![];
        let focused = items
            .iter()
            .position(|p| Some(&p.id) == self.pending.selected.as_ref());
        let hint = if self.editing() {
            "Editing · Enter save · Esc cancel"
        } else if focused.is_some() {
            "↕ · Enter edit · Del remove · Ctrl+Enter now"
        } else {
            "Ctrl+P · Edit, remove or send now"
        };
        let count = room.saturating_sub(1).min(3);
        let start = (focused.unwrap_or_default() + 1).saturating_sub(count);
        for (i, p) in items.iter().enumerate().skip(start).take(count) {
            let label = if p.steer {
                "Steer"
            } else if p.kind == "compact" {
                "Compact"
            } else {
                "Queue"
            };
            let text = masked(&p.draft.text).replace(['\n', '\t'], " ");
            let selected = focused == Some(i);
            let prefix = if selected { "❯" } else { "·" };
            let line = format!("{prefix} {label} {}/{}  {text}", i + 1, items.len());
            rows.push(Row::new(
                &fit(&line, width),
                if selected { Ink::Selected } else { Ink::Plain },
            ));
        }
        rows.push(Row::new(&fit(hint, width), Ink::Muted));
        rows
    }
}
