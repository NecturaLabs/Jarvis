//! The names of new chats, made while nobody needs the model.

use std::{
    collections::VecDeque,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use serde_json::Value;
use tokio::time::Instant;

use super::{
    life::Life,
    line::{Stop, Told},
    turn::{Asked, Title},
};
use crate::store::nanos;

/// How many chats wait for a name at once. The others keep their first words.
const MOST: usize = 12;

struct Job {
    profile: String,
    request: String,
    /// The browser session whose request made the chat.
    session: String,
    title: Title,
    stop: Stop,
    /// It gave way once.
    is_again: bool,
}

#[derive(Default)]
struct State {
    waiting: VecDeque<Arc<Job>>,
    now: Option<Arc<Job>>,
    is_at_work: bool,
}

#[derive(Default)]
pub struct Titles(Mutex<State>);

impl Titles {
    fn lock(&self) -> MutexGuard<'_, State> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Gives up the names that an account, or one of its browser sessions, waits for.
    pub fn stop(&self, profile: &str, session: Option<&str>) {
        let state = self.lock();
        for job in state.waiting.iter().chain(&state.now) {
            if job.profile == profile && session.is_none_or(|session| job.session == session) {
                job.stop.set();
            }
        }
    }

    /// Lets one that gave way try once more. Returns whether there was room.
    fn waits_again(&self, job: &Job) -> bool {
        let mut state = self.lock();
        let has_room = state.waiting.len() < MOST;
        if has_room {
            state.waiting.push_front(Arc::new(Job {
                profile: job.profile.clone(),
                request: job.request.clone(),
                session: job.session.clone(),
                title: Title {
                    chat: job.title.chat.clone(),
                    words: job.title.words.clone(),
                    reply: job.title.reply.clone(),
                    until: job.title.until,
                },
                stop: job.stop.clone(),
                is_again: true,
            }));
        }
        has_room
    }

    /// The next one, or none, and then nobody is at work.
    fn next(&self) -> Option<Arc<Job>> {
        let mut state = self.lock();
        state.now = state.waiting.pop_front();
        state.is_at_work = state.now.is_some();
        state.now.clone()
    }
}

impl Life {
    /// Names a chat that `request` of `session` made, when there is time.
    pub(super) fn name(self: &Arc<Self>, whose: (&str, &str, &str), title: Title) {
        let (profile, request, session) = whose;
        let job = Arc::new(Job {
            profile: profile.to_owned(),
            request: request.to_owned(),
            session: session.to_owned(),
            title,
            stop: Stop::default(),
            is_again: false,
        });
        let is_full = {
            let mut state = self.titles.lock();
            let is_full = state.waiting.len() >= MOST;
            if !is_full {
                state.waiting.push_back(Arc::clone(&job));
                if std::mem::replace(&mut state.is_at_work, true) {
                    return;
                }
            }
            is_full
        };
        let life = Arc::clone(self);
        tokio::spawn(async move {
            if is_full {
                life.end_title(&job, Told::default()).await;
                return;
            }
            while let Some(job) = life.titles.next() {
                let ends_when_revoked = async {
                    life.revoked(&job.profile).await;
                    job.stop.set();
                    std::future::pending::<()>().await;
                };
                tokio::select! {
                    () = life.name_one(&job) => {}
                    () = ends_when_revoked => {}
                }
            }
        });
    }

    async fn name_one(self: &Arc<Self>, job: &Arc<Job>) {
        let left = job.title.until.saturating_sub(nanos());
        let end = Instant::now() + Duration::from_nanos(left.try_into().unwrap_or(0));
        let Some(idle) = self.line.idle(end, &job.stop).await else {
            self.end_title(job, signed_out(job)).await;
            return;
        };
        let asked = Asked::Title {
            profile: &job.profile,
            request: &job.request,
            title: &job.title,
            infers: true,
        };
        let is_done = {
            let stop = async {
                tokio::select! {
                    () = idle.is_needed() => {}
                    () = job.stop.wait() => {}
                }
                signed_out(job)
            };
            match self.work(&asked).await {
                Ok(work) => work.answer(stop).await.ok() != Some(Value::Bool(false)),
                Err(_) => true, // the Python server is gone: the name's time ends by itself
            }
        };
        drop(idle);
        if is_done {
            return;
        }
        let is_over = job.is_again || job.stop.is_set() || job.title.until <= nanos();
        if is_over || !self.titles.waits_again(job) {
            self.end_title(job, signed_out(job)).await;
        }
    }

    /// The chat keeps its first words.
    async fn end_title(&self, job: &Job, told: Told) {
        let asked = Asked::Title {
            profile: &job.profile,
            request: &job.request,
            title: &job.title,
            infers: false,
        };
        if let Ok(work) = self.work(&asked).await {
            let _ = work.answer(async { told }).await;
        }
    }
}

fn signed_out(job: &Job) -> Told {
    Told {
        signed_out: job.stop.is_set(),
        ..Told::default()
    }
}
