//! The router and turn worker share one queue. Only the worker can claim a
//! message. The router can still edit the unclaimed entries during a slow call.
use super::*;

#[derive(Clone, Default)]
pub(super) struct Followups {
    items: VecDeque<Value>,
    settling: bool,
    interrupt: bool,
}

impl Followups {
    fn valid(kind: &str, text: &str) -> bool {
        !text.trim().is_empty()
            && match kind {
                "message" => true,
                "compact" => text.split_whitespace().next() == Some("/compact"),
                "command" => {
                    text.starts_with(['/', '!'])
                        && text.split_whitespace().next() != Some("/compact")
                }
                _ => false,
            }
    }

    fn update(&mut self, msg: &Value, session: &str) -> Option<bool> {
        let action = field(msg, "type");
        let text = field(msg, "text");
        let id = field(msg, "id");
        if msg["session_id"].as_str().is_some_and(|s| s != session) {
            return None;
        }
        let index = self.items.iter().position(|e| e["id"] == id);
        match action {
            "recall" => {
                let i = if id.is_empty() {
                    self.items.iter().rposition(|e| e["text"] == text)?
                } else {
                    index?
                };
                self.items.remove(i)?;
            }
            "queue_edit" => {
                let entry = &mut self.items[index?];
                if !Self::valid(field(entry, "kind"), text) {
                    return None;
                }
                entry["text"] = json!(text);
            }
            "send_now" => {
                let mut item = self.items.remove(index?)?;
                item["type"] = json!("queue");
                item["priority"] = json!(true);
                self.items.push_front(item);
                return Some(true);
            }
            "queue" | "steer" | "interrupt_compact" => {
                let compact = action == "interrupt_compact";
                let kind = if compact {
                    "compact"
                } else {
                    msg["kind"].as_str().unwrap_or("message")
                };
                if index.is_some()
                    || !Self::valid(kind, text)
                    || (action == "steer" && kind != "message")
                {
                    return None;
                }
                let id = if id.is_empty() {
                    jarvis_engine::conversation::id()
                } else {
                    id.to_owned()
                };
                let item = json!({"type":if compact {"queue"} else {action},"kind":kind,
                    "session_id":session,"text":text,"id":id,"priority":compact});
                if compact {
                    self.items.push_front(item);
                } else if action == "steer" || msg["front"] == true {
                    let pos = self
                        .items
                        .partition_point(|e| e["priority"] == true || e["type"] == "steer");
                    self.items.insert(pos, item);
                } else {
                    self.items.push_back(item);
                }
                return Some(compact);
            }
            _ => return None,
        }
        Some(false)
    }
}

impl LiveSnapshot {
    fn publish(&self, tx: &Sender<Value>) {
        let _ = tx.send(
            json!({"type":"pending","session_id":self.session_id,"items":self.followups.items}),
        );
    }

    pub(super) fn route(&mut self, msg: &Value, tx: &Sender<Value>, cancel: &AtomicBool) -> bool {
        let result = self.followups.update(msg, &self.session_id);
        match result {
            Some(true) => {
                if self.followups.settling && msg["type"] == "send_now" {
                    #[cfg(target_os = "linux")]
                    self.jobs.handoff(tx, &self.session_id);
                    self.followups.interrupt = true;
                } else {
                    cancel.store(true, Ordering::Release);
                }
                let _ = tx.send(json!({"type":"progress","phase":"stopping"}));
            }
            None => {
                let _ = tx.send(json!({"type":"notice","text":"That queue item changed or is no longer available."}));
            }
            _ => {}
        }
        self.publish(tx);
        result.is_some() && matches!(field(msg, "type"), "queue" | "steer" | "interrupt_compact")
    }

    pub(super) fn waiting(&self) -> bool {
        !self.followups.items.is_empty()
    }

    pub(super) fn claim(&mut self, tx: &Sender<Value>, steer: bool) -> Option<Value> {
        if steer && self.followups.items.front()?["type"] != "steer" {
            return None;
        }
        let item = self.followups.items.pop_front()?;
        self.publish(tx);
        Some(item)
    }

    pub(super) fn settling(&mut self, active: bool, cancel: &AtomicBool) {
        self.followups.settling = active;
        if !active && std::mem::take(&mut self.followups.interrupt) {
            cancel.store(true, Ordering::Release);
        }
    }
}
