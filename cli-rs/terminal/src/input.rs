//! Input history belongs to the editor. Conversation history may include
//! summaries and generated text, and is only a fallback for older cores.
use crate::{
    draft::{Draft, large},
    field,
    text::{fit, masked},
};
use crossterm::event::{KeyCode as K, KeyModifiers as M};
use serde_json::{Value, json};
use std::collections::VecDeque;

const CAPACITY: usize = 200;

fn eligible(text: &str) -> bool {
    !text.trim().is_empty()
        && !text.contains("[Image #")
        && !text.contains("[Video #")
        && !text.contains("[Pasted text #")
        && !text.contains("[redacted]")
        && masked(text) == text
}

#[derive(Default)]
pub(crate) struct Recall {
    entries: VecDeque<Draft>,
    browsing: Option<(usize, Draft)>,
    persist: bool,
}

impl Recall {
    pub fn new(initial: &Value) -> Self {
        let persisted = initial["input_history"].as_array();
        let mut recall = Self {
            persist: persisted.is_some(),
            ..Self::default()
        };
        let source = persisted.or_else(|| initial["history"].as_array());
        for item in source.into_iter().flatten().rev() {
            let text = if recall.persist {
                item.as_str().unwrap_or_default()
            } else if field(item, "role") == "user" {
                field(item, "content")
            } else {
                continue;
            };
            // Going back, the later of two equal entries was already kept.
            if !large(text)
                && eligible(text)
                && recall.entries.front().is_none_or(|e| e.text != text)
            {
                let mut draft = Draft::default();
                draft.insert(text);
                recall.entries.push_front(draft);
                if recall.entries.len() == CAPACITY {
                    break;
                }
            }
        }
        recall
    }

    pub fn edited(&mut self) {
        self.browsing = None;
    }

    pub fn browsing(&self) -> bool {
        self.browsing.is_some()
    }

    pub fn browse(&mut self, draft: &mut Draft, down: bool) {
        let count = self.entries.len();
        let (index, original) = self.browsing.get_or_insert_with(|| (count, draft.clone()));
        *index = index
            .saturating_add_signed(if down { 1 } else { -1 })
            .min(count);
        *draft = self.entries.get(*index).unwrap_or(original).clone();
        if *index == count {
            self.browsing = None;
        }
    }

    pub fn accept(&mut self, mut draft: Draft) -> Option<Value> {
        if draft.has_media() {
            return None;
        }
        let text = draft.expand();
        if !eligible(&text) {
            return None;
        }
        // A collapsed paste can trim to a short string. Its marker and body
        // must still stay together in this editor and never go to storage.
        let save = self.persist && draft.text.trim() == text && !large(&draft.text);
        draft.move_to(draft.text.len(), false);
        self.edited();
        if self.entries.back().is_some_and(|e| e.expand() == text) {
            return None;
        }
        self.entries.push_back(draft);
        if self.entries.len() > CAPACITY {
            self.entries.pop_front();
        }
        save.then(|| json!({"type":"input_history","text":text}))
    }
}

pub(crate) fn session_title(text: &str) -> String {
    for line in masked(text).lines() {
        let line = line.split_whitespace().collect::<Vec<_>>().join(" ");
        let label = line.trim_start_matches(['#', ' ']);
        if !label.is_empty() {
            return fit(label, 40);
        }
    }
    String::new()
}

pub(crate) struct Shortcut {
    pub code: K,
    pub mods: M,
    pub label: String,
}

pub(crate) fn ptt_key(data: &Value) -> Shortcut {
    let name = field(data, "ptt_key").trim().to_ascii_lowercase();
    parse_key(&name).unwrap_or_else(|| Shortcut {
        code: K::Char('g'),
        mods: M::CONTROL,
        label: "CTRL+G".into(),
    })
}

fn parse_key(name: &str) -> Option<Shortcut> {
    let mut parts = name.rsplit('-');
    let key = parts.next()?;
    let mut mods = M::NONE;
    for part in parts {
        let flag = match part {
            "c" | "ctrl" => M::CONTROL,
            "s" | "shift" => M::SHIFT,
            "a" | "alt" => M::ALT,
            _ => return None,
        };
        if mods.contains(flag) {
            return None;
        }
        mods |= flag;
    }
    let code = match key {
        "space" if !mods.is_empty() => K::Char(' '),
        "insert" => K::Insert,
        "delete" => K::Delete,
        "home" => K::Home,
        "end" => K::End,
        "pageup" => K::PageUp,
        "pagedown" => K::PageDown,
        "up" => K::Up,
        "down" => K::Down,
        "left" => K::Left,
        "right" => K::Right,
        s if s.len() == 1 && mods.intersects(M::CONTROL | M::ALT) => {
            let c = s.chars().next().filter(char::is_ascii_alphanumeric)?;
            K::Char(if mods.contains(M::SHIFT) {
                c.to_ascii_uppercase()
            } else {
                c
            })
        }
        s => K::F(
            s.strip_prefix('f')?
                .parse()
                .ok()
                .filter(|n| (1..=24).contains(n))?,
        ),
    };
    let mut label = String::new();
    for (modifier, prefix) in [
        (M::CONTROL, "CTRL+"),
        (M::ALT, "ALT+"),
        (M::SHIFT, "SHIFT+"),
    ] {
        if mods.contains(modifier) {
            label.push_str(prefix);
        }
    }
    label.push_str(&key.to_ascii_uppercase());
    Some(Shortcut { code, mods, label })
}
