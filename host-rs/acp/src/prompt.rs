//! A prompt from its first line to its answer: the messages Jarvis sent itself, `/clear`, and requests,
//! one at a time.

use std::{
    io,
    panic::{AssertUnwindSafe, catch_unwind},
    sync::{Arc, Mutex},
};

use jarvis_program::log::{Event, Level};
use jarvis_settings::words::strip;
use serde_json::{Value, json};

use crate::{
    Delivery, Reply,
    blocks::{self, Block},
    latch::Latch,
    said::{LIMITS, SAID},
    server::{Params, Server, Wrong, idle, not_kept},
    session::{Note, Run, Session, State},
    steps::Pace,
    store,
    wire::Id,
};

const MOST_WAITING: usize = LIMITS.at("waiting_prompts").whole();
const CANCELLED: &str = "cancelled";
const REFUSAL: &str = "refusal";
const END: &str = "end_turn";

/// How the work on a request ended.
enum Ended {
    /// The prompt was refused, with these words to the user or, once it was stopped, without.
    Refused(bool),
    Unread,
    Answered,
    /// The kind of failure.
    Failed(String),
}

impl Server {
    pub fn prompt(self: &Arc<Self>, id: &Id, params: Params<'_>) -> Result<(), Wrong> {
        let session = self.session(params)?;
        let blocks = blocks::read(params.get("prompt")).ok_or_else(Wrong::no_prompt)?;
        if let Some(note) = self.announced(&blocks) {
            if note.is_none() {
                self.audit(json!({
                    "event": "acp_refused",
                    "reason": "forged_announcement",
                    "session": session.id,
                }));
            }
            let stops = session.stops();
            let (server, shown) = (Arc::clone(self), id.clone());
            self.start("acp-announcement", id, move || {
                server.show(&shown, &session, note, stops);
            });
            return Ok(());
        }
        if blocks::is_clear(&blocks) {
            return self.clear(id, session);
        }
        self.take(id, &session, blocks, None)
    }

    /// Runs `work` on a thread of its own. Without one the request `id` gets an error.
    fn start(&self, name: &str, id: &Id, work: impl FnOnce() + Send + 'static) -> bool {
        let is_started = self.crew.start(name, work);
        if !is_started {
            self.error(id, &Wrong::failed("failed"));
        }
        is_started
    }

    fn stopped(&self, id: &Id, reason: &str) {
        self.result(id, &json!({"stopReason": reason}));
    }

    fn audit(&self, event: Value) {
        let _ = catch_unwind(AssertUnwindSafe(|| self.agents.audit(event))); // the log has it
    }

    // What Jarvis sent itself

    /// The announcement when a prompt is one that Jarvis sent into the thread, and `Some(None)` when it
    /// only begins like one. The model sees neither.
    fn announced(&self, blocks: &[Block]) -> Option<Option<Delivery>> {
        let pushes = self.pushes.as_ref()?;
        let words = blocks::words(blocks);
        pushes.is_marked(&words).then(|| {
            let is_alone = blocks::is_words_alone(blocks);
            is_alone.then(|| pushes.verified(strip(&words))).flatten()
        })
    }

    /// Answers one with its words. All under the session's lock, so that they stand whole before the
    /// reply to a prompt that comes next, and never within one that is written now.
    fn show(&self, id: &Id, session: &Session, note: Option<Delivery>, stops: u64) {
        let mut state = session.state();
        if session.is_closed() {
            return self.error(id, &Wrong::no_session());
        }
        if session.stops() != stops || self.closing.is_set() {
            return self.stopped(id, CANCELLED);
        }
        if session.run().is_some() {
            if let Some(mut note) = note {
                let key = (note.id, note.at);
                if let Some(waiting) = state.notes.iter().find(|waiting| waiting.key() == key) {
                    note.words = waiting.words().to_owned(); // whole, as the message was cut
                }
                state.keep(Note::Sent(note));
            }
            return self.error(id, &Wrong::busy());
        }
        let Some(note) = note else {
            self.say(
                session,
                None,
                "agent_message_chunk",
                SAID.at("forged").words(),
            );
            return self.stopped(id, REFUSAL);
        };
        if self.say(session, None, "agent_message_chunk", &note.words) {
            state.drop_note((note.id, note.at));
        }
        self.stopped(id, END);
    }

    // `/clear`

    /// Forgets the conversation without the model. After a request that was stopped it waits for its end,
    /// and for a `/clear` that waits already.
    fn clear(self: &Arc<Self>, id: &Id, session: Arc<Session>) -> Result<(), Wrong> {
        let mut state = session.state();
        let Some(run) = session.run() else {
            drop(state);
            return self.clear_now(id, &session);
        };
        if !run.cancel.is_set() {
            return Err(Wrong::busy());
        }
        if state.waiting >= MOST_WAITING {
            return Err(Wrong::busy());
        }
        state.waiting += 1;
        let done = Arc::new(Latch::default());
        let before = state.clearing.replace(Arc::clone(&done));
        drop(state);
        let (server, cleared, end) = (Arc::clone(self), id.clone(), Arc::clone(&done));
        let waits = Arc::clone(&session);
        let is_started = self.start("acp-clear-wait", id, move || {
            run.finished.wait(server.limits.stopped);
            if let Some(before) = before {
                before.wait(server.limits.stopped);
            }
            waits.state().waiting -= 1;
            server.attempt(&cleared, || server.clear_now(&cleared, &waits));
            end.set();
        });
        if !is_started {
            session.state().waiting -= 1;
            done.set();
        }
        Ok(())
    }

    fn clear_now(&self, id: &Id, session: &Session) -> Result<(), Wrong> {
        let mut state = idle(session)?;
        forget(&mut state);
        if let Some(store) = &self.store {
            store.clear(&session.id).map_err(|error| {
                not_kept(&error);
                Wrong::failed("failed")
            })?;
        }
        drop(state);
        self.audit(json!({"event": "acp_cleared", "session": session.id}));
        self.say(
            session,
            None,
            "agent_message_chunk",
            SAID.at("cleared").words(),
        );
        self.stopped(id, END);
        Ok(())
    }

    // Requests

    /// Begins a request, unless the session is at one. After one that was stopped, and after a `/clear`,
    /// it waits; `stops` then says how often the session had been stopped before that.
    fn take(
        self: &Arc<Self>,
        id: &Id,
        session: &Arc<Session>,
        blocks: Vec<Block>,
        stops: Option<u64>,
    ) -> Result<(), Wrong> {
        let mut state = session.state();
        if session.is_closed() {
            return Err(Wrong::no_session());
        }
        let had_waited = stops.is_some();
        let stops = stops.unwrap_or_else(|| session.stops());
        if self.closing.is_set() || stops != session.stops() {
            self.stopped(id, CANCELLED);
            return Ok(());
        }
        let run = session.run();
        if !had_waited {
            let clearing = state.clearing.clone().filter(|clearing| !clearing.is_set());
            if clearing.is_some() || run.as_ref().is_some_and(|run| run.cancel.is_set()) {
                if state.waiting >= MOST_WAITING {
                    return Err(Wrong::busy());
                }
                state.waiting += 1;
                drop(state);
                let (server, later, waits) = (Arc::clone(self), id.clone(), Arc::clone(session));
                let is_started = self.start("acp-prompt-wait", id, move || {
                    if let Some(run) = run {
                        run.finished.wait(server.limits.stopped);
                    }
                    if let Some(clearing) = clearing {
                        clearing.wait(server.limits.stopped);
                    }
                    waits.state().waiting -= 1;
                    server.attempt(&later, || server.take(&later, &waits, blocks, Some(stops)));
                });
                if !is_started {
                    session.state().waiting -= 1;
                }
                return Ok(());
            }
        }
        if run.is_some() {
            return Err(Wrong::busy());
        }
        let Some(run) = session.begin(stops) else {
            self.stopped(id, CANCELLED);
            return Ok(());
        };
        drop(state);
        let (server, answered) = (Arc::clone(self), id.clone());
        let (of, now) = (Arc::clone(session), Arc::clone(&run));
        let is_started = self.start("acp-prompt", id, move || {
            let ended = server.work(&of, &now, &blocks);
            // The app may send the next prompt once it reads the answer to this one.
            of.release(&now);
            server.end(&answered, &now, ended);
        });
        if !is_started {
            session.release(&run);
        }
        Ok(())
    }

    fn end(&self, id: &Id, run: &Run, ended: Ended) {
        let is_cancelled = run.cancel.is_set();
        match ended {
            Ended::Refused(true) => self.stopped(id, REFUSAL),
            Ended::Refused(false) => self.stopped(id, CANCELLED),
            Ended::Unread => self.error(id, &Wrong::failed("unread")),
            Ended::Answered | Ended::Failed(_) if is_cancelled => self.stopped(id, CANCELLED),
            Ended::Answered => self.stopped(id, END),
            Ended::Failed(kind) => self.error(id, &Wrong::broken(&kind)),
        }
    }

    fn work(&self, session: &Session, run: &Arc<Run>, blocks: &[Block]) -> Ended {
        let checked = catch_unwind(AssertUnwindSafe(|| blocks::checked(blocks, &*self.agents)));
        let reply = Reply {
            server: self,
            session,
            run,
            pace: Mutex::new(Pace::default()),
        };
        let (words, pictures) = match checked {
            Ok(Ok(checked)) => checked,
            Ok(Err(why)) => return Ended::Refused(reply.say(&why)),
            Err(_) => return Ended::Unread,
        };
        if run.cancel.is_set() {
            return Ended::Refused(false);
        }
        self.flush(session, run);
        let answered = catch_unwind(AssertUnwindSafe(|| {
            self.catch_up(session);
            let agent = session.state().agent().ok_or("NoAgent")?;
            agent.answer(&words, &pictures, &reply)
        }));
        let answer = match answered.unwrap_or_else(|_| Err("panic".into())) {
            Ok(answer) => answer,
            Err(kind) => {
                Event::new(
                    Level::Warning,
                    "acp.request.failed",
                    "A request of a coding app failed",
                )
                .error(&kind)
                .write();
                return Ended::Failed(kind);
            }
        };
        self.keep(session);
        if !run.cancel.is_set() {
            reply.finish(&answer);
            self.flush(session, run); // what came meanwhile
        }
        Ended::Answered
    }

    // What is kept

    /// Whether all kept sessions were forgotten after this one was read or cleared.
    fn is_forgotten(&self, session: &Session) -> bool {
        let forgotten = self.store.as_ref().map(store::Store::forgotten);
        forgotten.is_some_and(|at| at > session.state().synced)
    }

    /// Forgets what was forgotten elsewhere since.
    fn catch_up(&self, session: &Session) {
        if self.is_forgotten(session) {
            forget(&mut session.state());
            self.audit(json!({"event": "acp_forgotten", "session": session.id}));
        }
    }

    /// Writes a session down. A reply that was given never fails by it.
    fn keep(&self, session: &Session) {
        let kept = catch_unwind(AssertUnwindSafe(|| self.write_down(session)));
        if let Err(error) = kept.unwrap_or_else(|_| Err(io::ErrorKind::Other.into())) {
            not_kept(&error);
        }
    }

    fn write_down(&self, session: &Session) -> io::Result<()> {
        let Some(store) = self.store.as_ref().filter(|_| !self.is_forgotten(session)) else {
            return Ok(());
        };
        let (agents, mode, effort) = {
            let state = session.state();
            (
                state.agents.clone(),
                state.mode.clone(),
                state.effort.clone(),
            )
        };
        jarvis_system::folder::make(&store.folder)?;
        for (mode, agent) in &agents {
            agent.save(&store.conversation(&session.id, mode))?;
        }
        store.set_settings(&session.id, &mode, &effort)?;
        if self.is_forgotten(session) {
            return store.forget(&session.id); // forgotten while this wrote
        }
        store.prune()
    }
}

/// Makes every agent of a session forget. After it the memory matches what is kept.
fn forget(state: &mut State) {
    for (_, agent) in &state.agents {
        agent.forget();
    }
    state.synced = store::now();
}
