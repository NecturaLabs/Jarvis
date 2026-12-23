//! What an app is shown of a request while an agent answers it.

use std::sync::{Arc, Mutex};

use serde_json::{Value, json};

use crate::{
    latch::lock,
    said::{APART, SAID},
    server::Server,
    session::{Note, Run, Session, Written},
    steps::{self, Pace, Progress},
};

/// Takes what an agent tells of its answer. Nothing of it is shown once the request was stopped.
pub struct Reply<'a> {
    pub(crate) server: &'a Server,
    pub(crate) session: &'a Session,
    pub(crate) run: &'a Arc<Run>,
    pub(crate) pace: Mutex<Pace>,
}

impl Reply<'_> {
    /// Whether nobody waits for it any more. The agent looks often, and ends soon.
    pub fn is_stopped(&self) -> bool {
        self.run.cancel.is_set() || self.server.closing.is_set()
    }

    /// The reply as far as it is written. What was shown cannot be taken back, so a draft that does not
    /// go on from the last one follows it, set apart.
    pub fn draft(&self, draft: &str) {
        let mut written = lock(&self.run.written);
        let piece = next_piece(&written, draft).unwrap_or_else(|| apart(&written, draft));
        draft.clone_into(&mut written.draft);
        self.write(&mut written, &piece);
    }

    /// A line about the work, which is no part of the reply.
    pub fn note(&self, words: &str) {
        self.server.think(self.session, self.run, words);
    }

    /// The model has to load first.
    pub fn waking(&self) {
        self.note(SAID.at("waking").words());
    }

    pub fn still_waking(&self) {
        self.note(SAID.at("loading").words());
    }

    /// An event of the audit log. A call and how it ended are shown, as a reply can claim what no call
    /// did.
    pub fn recorded(&self, event: &Value) {
        if let Some(line) = steps::line(event) {
            self.note(&line);
        }
    }

    pub fn progress(&self, progress: &Progress) {
        let line = lock(&self.pace).line(progress);
        if let Some(line) = line {
            self.note(&line);
        }
    }

    /// Shows what of the whole reply was not shown yet.
    pub(crate) fn finish(&self, reply: &str) {
        let reply = jarvis_settings::words::strip(reply);
        let mut written = lock(&self.run.written);
        if reply.is_empty() {
            if written.total.is_empty() {
                self.write(&mut written, SAID.at("no_reply").words());
            }
            return;
        }
        let piece = next_piece(&written, reply).unwrap_or_else(|| {
            if written.total.contains(reply) {
                String::new()
            } else {
                apart(&written, reply)
            }
        });
        reply.clone_into(&mut written.draft);
        self.write(&mut written, &piece);
    }

    /// Writes words that Jarvis says itself. False once the request was stopped.
    pub(crate) fn say(&self, words: &str) -> bool {
        self.write(&mut lock(&self.run.written), words)
    }

    fn write(&self, written: &mut Written, piece: &str) -> bool {
        self.server.write(self.session, self.run, written, piece)
    }
}

/// What a draft adds to the one before it, when it goes on from there.
fn next_piece(written: &Written, draft: &str) -> Option<String> {
    let before = Some(written.draft.as_str()).filter(|before| !before.is_empty());
    before
        .and_then(|before| draft.strip_prefix(before))
        .map(str::to_owned)
}

fn apart(written: &Written, words: &str) -> String {
    let between = if written.total.is_empty() { "" } else { APART };
    format!("{between}{words}")
}

impl Server {
    /// Writes a piece of a reply. False when nothing was written.
    pub(crate) fn write(
        &self,
        session: &Session,
        run: &Run,
        written: &mut Written,
        piece: &str,
    ) -> bool {
        if piece.is_empty() || !self.say(session, Some(run), "agent_message_chunk", piece) {
            return false;
        }
        written.total.push_str(piece);
        true
    }

    pub(crate) fn think(&self, session: &Session, run: &Run, words: &str) {
        self.say(session, Some(run), "agent_thought_chunk", words);
    }

    pub(crate) fn say(
        &self,
        session: &Session,
        run: Option<&Run>,
        kind: &str,
        words: &str,
    ) -> bool {
        let content = json!({"type": "text", "text": words});
        let update = json!({"sessionUpdate": kind, "content": content});
        self.update(session, run, &update)
    }

    /// Writes the announcements that came while no reply was written.
    pub(crate) fn flush(&self, session: &Session, run: &Run) {
        let keys: Vec<_> = session.state().notes.iter().map(Note::key).collect();
        for key in keys {
            let note = {
                let state = session.state();
                state.notes.iter().find(|note| note.key() == key).cloned()
            };
            let Some(note) = note else {
                continue; // it was sent into the thread meanwhile
            };
            let mut written = lock(&run.written);
            let line = apart(&written, &note.line());
            if !self.write(session, run, &mut written, &line) {
                return;
            }
            drop(written);
            session.state().drop_note(key);
        }
    }
}
