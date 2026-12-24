//! Who may start a request, and whose turn at the model it is.
//!
//! One lock decides all of it: the one request of an account, the line for the model, files that are
//! being changed, stops that came before their request, and a restart.

use std::{
    collections::{HashMap, HashSet, VecDeque},
    sync::{
        Arc, Mutex, MutexGuard, PoisonError,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};

use jarvis_contracts::LIMITS;
use jarvis_tools_web::wire::Later;
use serde::Serialize;
use tokio::{
    sync::Notify,
    time::{Instant, timeout, timeout_at},
};

use crate::engine::{calls, turn::Turns};

/// Requests that wait for their first turn at the model.
const LONGEST_LINE: usize = 24;
/// How long the next request of an account waits for a finished one to let go.
const LET_GO: Duration = Duration::from_secs(5);
/// How long a stop waits for a request that was not seen yet, and how many an account keeps.
const STOP_KEPT: Duration =
    Duration::from_secs(LIMITS.at("early_stop").at("seconds").whole() as u64);
const STOPS_KEPT: usize = LIMITS.at("early_stop").at("account").whole();
/// How often a waiting request hears its place.
const PLACE_TOLD: Duration = Duration::from_secs(1);

/// Why a request does not start.
#[derive(Clone, Debug, PartialEq)]
pub enum Refused {
    /// It was stopped, also before it arrived.
    Stopped,
    /// The service is restarting.
    Draining,
    /// The account's request runs in this other chat.
    Elsewhere(String),
    /// The account has a request, or the line is full.
    Busy,
}

/// A stop that several may ask for and wait for.
#[derive(Clone, Default)]
pub struct Stop(Arc<(AtomicBool, Notify)>);

impl Stop {
    pub fn set(&self) {
        self.0.0.store(true, Ordering::Release);
        self.0.1.notify_waiters();
    }

    pub fn is_set(&self) -> bool {
        self.0.0.load(Ordering::Acquire)
    }

    pub async fn wait(&self) {
        let told = self.0.1.notified();
        tokio::pin!(told);
        told.as_mut().enable();
        if !self.is_set() {
            told.await;
        }
    }
}

/// What names a request.
#[derive(Clone, Default)]
pub struct Asked {
    pub profile: String,
    pub request: String,
    /// The browser session that sent it.
    pub session: String,
    /// The chat it is for, empty for a call that is in none.
    pub chat: String,
}

/// How a request was stopped. A sign-out or a revoked account is none of these.
#[derive(Clone, Copy, Debug, Default, PartialEq, Serialize)]
pub struct Told {
    /// The person stopped it.
    pub asked: bool,
    /// And sent another message in its place.
    pub replaced: bool,
    /// Its session signed out: nothing of it is kept for later.
    pub signed_out: bool,
    /// The service restarts: it is kept to go on.
    pub cut: bool,
}

/// How a stop ends the request.
#[derive(Clone, Copy, Default)]
pub struct Manner {
    /// Let the tools that run now finish first.
    pub settles: bool,
    /// Another message is sent in its place.
    pub replaces: bool,
}

struct Seat {
    asked: Asked,
    stop: Stop,
    told: Told,
    /// It has a run that pages may name by its chat.
    is_run: bool,
    /// Its run made its last event.
    is_over: bool,
    /// Its reply is sent. It lets go in a moment.
    is_ending: bool,
    /// It has had a turn at the model.
    has_started: bool,
    /// It has one now.
    holds: bool,
    /// It waits for one.
    wants: bool,
    /// The turn it has was asked for.
    is_ready: bool,
    /// The tools that run now.
    tools: HashSet<u64>,
    /// It stops when they have ended.
    settles: bool,
}

#[derive(Default)]
struct State {
    next: u64,
    seats: HashMap<u64, Seat>,
    /// Those that wait for the model, first come first served.
    line: VecDeque<u64>,
    /// Those that had their first turn and are not done yet.
    active: Vec<u64>,
    /// Accounts whose files are being changed.
    editing: HashSet<String>,
    stops: HashMap<String, VecDeque<(String, Instant)>>,
    /// A title is made in an idle moment.
    names_chat: bool,
    is_draining: bool,
}

impl State {
    fn holds(&self, profile: &str) -> bool {
        self.editing.contains(profile) || self.of(profile).next().is_some()
    }

    /// The requests of an account that run or wait.
    fn of<'a>(&'a self, profile: &'a str) -> impl Iterator<Item = &'a Seat> {
        self.seats
            .values()
            .filter(move |seat| seat.asked.profile == profile)
    }

    fn is_ending(&self, profile: &str) -> bool {
        self.of(profile).any(|seat| seat.is_ending)
    }

    /// Whether `id` is first and the model has a turn for it.
    fn is_next(&self, id: u64, slots: usize) -> bool {
        let taken = self.seats.values().filter(|seat| seat.holds).count();
        self.line.front() == Some(&id) && taken + usize::from(self.names_chat) < slots
    }

    fn take(&mut self, id: u64) {
        self.line.pop_front();
        if let Some(seat) = self.seats.get_mut(&id) {
            seat.wants = false;
            seat.holds = true;
            seat.has_started = true;
        }
        if !self.active.contains(&id) {
            self.active.push(id);
        }
    }

    /// Whether a stop came before `request` did. It is forgotten either way.
    fn stopped_early(&mut self, asked: &Asked) -> bool {
        let Some(kept) = self.stops.get_mut(&asked.profile) else {
            return false;
        };
        kept.retain(|(_, at)| at.elapsed() < STOP_KEPT);
        let before = kept.len();
        kept.retain(|(request, _)| *request != asked.request);
        let came = kept.len() < before;
        if kept.is_empty() {
            self.stops.remove(&asked.profile);
        }
        came
    }
}

/// The line, for all accounts.
pub struct Line {
    state: Mutex<State>,
    changed: Notify,
    slots: usize,
}

/// A request's place, given up when this is dropped.
pub struct Ticket {
    line: Arc<Line>,
    id: u64,
    pub stop: Stop,
}

/// The account in the name of a seat, which may say after it what the seat is for.
fn account_of(profile: &str) -> &str {
    profile.split(':').next().unwrap_or(profile)
}

/// A request's place at the model. It ends with its [`Ticket`].
pub struct Calls {
    line: Arc<Line>,
    id: u64,
}

/// An account's files while they are changed.
pub struct Editing {
    line: Arc<Line>,
    profile: String,
}

/// The model in an idle moment, for the title of a chat.
pub struct Idle(Arc<Line>);

/// The line as one account may see it.
#[derive(Debug, PartialEq)]
pub struct Shown {
    pub slots: usize,
    pub running: usize,
    pub waiting: usize,
    /// Its own place, 0 for none.
    pub place: usize,
    pub is_running: bool,
}

impl Line {
    pub fn new(slots: usize) -> Arc<Self> {
        Arc::new(Self {
            state: Mutex::default(),
            changed: Notify::new(),
            slots,
        })
    }

    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Changes the state and tells everyone who waits for it.
    fn change<T>(&self, change: impl FnOnce(&mut State) -> T) -> T {
        let done = change(&mut self.lock());
        self.changed.notify_waiters();
        done
    }

    /// Waits until `look` finds something, at most until `end`.
    async fn until<T>(
        &self,
        end: Option<Instant>,
        mut look: impl FnMut(&mut State) -> Option<T>,
    ) -> Option<T> {
        loop {
            let changed = self.changed.notified();
            tokio::pin!(changed);
            changed.as_mut().enable(); // a change after the look is heard
            if let Some(found) = look(&mut self.lock()) {
                return Some(found);
            }
            match end {
                None => changed.await,
                Some(end) => timeout_at(end, changed).await.ok()?,
            }
        }
    }

    /// Puts a request in the line for its first turn. A page sends the next message as soon as a
    /// reply is done, which can be just before that one lets go: it is waited for.
    pub async fn admit(self: &Arc<Self>, asked: Asked, is_run: bool) -> Result<Ticket, Refused> {
        let let_go = |state: &mut State| (!state.is_ending(&asked.profile)).then_some(());
        self.until(Some(Instant::now() + LET_GO), let_go).await;
        let stop = Stop::default();
        let id = self.change(|state| {
            if state.stopped_early(&asked) {
                return Err(Refused::Stopped);
            }
            if state.is_draining {
                return Err(Refused::Draining);
            }
            let other = state
                .of(&asked.profile)
                .find(|seat| seat.is_run && !seat.is_over && seat.asked.chat != asked.chat);
            if let Some(other) = other {
                return Err(Refused::Elsewhere(other.asked.chat.clone()));
            }
            let waiting = state.line.iter().filter_map(|id| state.seats.get(id));
            let waiting = waiting.filter(|seat| !seat.has_started).count();
            if state.holds(&asked.profile) || waiting >= LONGEST_LINE {
                return Err(Refused::Busy);
            }
            state.next += 1;
            let id = state.next;
            state.line.push_back(id);
            let seat = Seat {
                asked,
                stop: stop.clone(),
                told: Told::default(),
                is_run,
                is_over: false,
                is_ending: false,
                has_started: false,
                holds: false,
                wants: true,
                is_ready: false,
                tools: HashSet::new(),
                settles: false,
            };
            state.seats.insert(id, seat);
            Ok(id)
        })?;
        Ok(Ticket {
            line: Arc::clone(self),
            id,
            stop,
        })
    }

    /// Whether an account has a request that runs or waits, or files that are being changed.
    pub fn holds(&self, profile: &str) -> bool {
        self.lock().holds(profile)
    }

    /// Whether a request in this chat has its place here, though it may not have begun again yet.
    pub fn is_for(&self, profile: &str, chat: &str) -> bool {
        let state = self.lock();
        (state.of(profile)).any(|seat| seat.is_run && seat.is_named("", chat))
    }

    /// Keeps the account's requests away while its files are changed.
    pub fn edit(self: &Arc<Self>, profile: &str) -> Result<Editing, Refused> {
        self.change(|state| {
            if state.holds(profile) {
                return Err(Refused::Busy);
            }
            state.editing.insert(profile.to_owned());
            Ok(())
        })?;
        Ok(Editing {
            line: Arc::clone(self),
            profile: profile.to_owned(),
        })
    }

    /// Stops the request that an account names by its ID, or by the chat in which it runs. One that
    /// did not arrive yet ends at once when it does. Returns whether one was stopped.
    pub fn stop(&self, profile: &str, request: &str, chat: &str, manner: Manner) -> bool {
        self.change(|state| {
            let mut stopped = false;
            for seat in state.seats.values_mut() {
                if seat.asked.profile != profile || !seat.is_named(request, chat) {
                    continue;
                }
                seat.told.asked = true;
                seat.told.replaced |= manner.replaces;
                if manner.settles && !seat.tools.is_empty() {
                    seat.settles = true;
                } else {
                    seat.stop.set();
                }
                stopped = true;
            }
            if !stopped && !request.is_empty() {
                let kept = state.stops.entry(profile.to_owned()).or_default();
                kept.push_back((request.to_owned(), Instant::now()));
                if kept.len() > STOPS_KEPT {
                    kept.pop_front();
                }
            }
            stopped
        })
    }

    /// Whether a request of an account is here that nobody stopped.
    pub fn goes_on(&self, profile: &str, request: &str) -> bool {
        let state = self.lock();
        let is_it = |seat: &&Seat| seat.asked.request == request;
        let seat = state.of(profile).find(is_it);
        seat.is_some_and(|seat| !seat.told.asked && !seat.stop.is_set())
    }

    /// Ends an account's request: it was revoked, or something that the request uses is gone.
    pub fn stop_profile(&self, profile: &str) {
        self.change(|state| {
            let seats = state.seats.values();
            for seat in seats.filter(|seat| seat.asked.profile == profile) {
                seat.stop.set();
            }
        });
    }

    /// Ends all that an account has here, the calls of its computers and of its look-ups, too.
    pub fn stop_account(&self, account: &str) {
        self.change(|state| {
            let seats = state.seats.values();
            for seat in seats.filter(|seat| account_of(&seat.asked.profile) == account) {
                seat.stop.set();
            }
        });
    }

    /// Ends what a browser session began: it signed out.
    pub fn stop_session(&self, profile: &str, session: &str) {
        if session.is_empty() {
            return;
        }
        self.change(|state| {
            for seat in state.seats.values_mut() {
                if seat.asked.profile == profile && seat.asked.session == session {
                    seat.told.signed_out = true;
                    seat.stop.set();
                }
            }
        });
    }

    /// Admits nobody any more and stops what runs, to go on after the restart. What a person
    /// stopped does not go on. Returns the chats and requests that will.
    pub fn drain(&self) -> Vec<Asked> {
        self.change(|state| {
            state.is_draining = true;
            let mut cut = Vec::new();
            for seat in state.seats.values_mut() {
                if seat.is_run && !seat.is_over && !seat.told.asked {
                    seat.told.cut = true;
                    cut.push(seat.asked.clone());
                    seat.stop.set();
                }
            }
            cut
        })
    }

    pub fn is_draining(&self) -> bool {
        self.lock().is_draining
    }

    pub fn shown(&self, profile: &str) -> Shown {
        let state = self.lock();
        let is_own = |id: &u64| {
            let seat = state.seats.get(id);
            seat.is_some_and(|seat| seat.asked.profile == profile)
        };
        Shown {
            slots: self.slots,
            running: state.active.len(),
            waiting: state.line.len(),
            place: state.line.iter().position(is_own).map_or(0, |at| at + 1),
            is_running: state.active.iter().any(is_own),
        }
    }

    /// The model once nobody waits for it or has it, `None` when that takes longer than until `end`
    /// or `stop` is set.
    pub async fn idle(self: &Arc<Self>, end: Instant, stop: &Stop) -> Option<Idle> {
        let free = self.until(Some(end), |state| {
            let is_busy = !state.line.is_empty()
                || state.names_chat
                || state.seats.values().any(|seat| seat.holds);
            (!is_busy && !stop.is_set()).then(|| state.names_chat = true)
        });
        tokio::select! {
            biased;
            () = stop.wait() => None,
            free = free => free.map(|()| Idle(Arc::clone(self))),
        }
    }
}

impl Seat {
    fn is_named(&self, request: &str, chat: &str) -> bool {
        (!request.is_empty() && self.asked.request == request)
            || (!chat.is_empty() && self.asked.chat == chat && !self.is_over)
    }
}

impl Ticket {
    /// Whether this is the place of that request. One of an older version had no name.
    pub fn is_of(&self, profile: &str, request: &str) -> bool {
        let is_it = |asked: &Asked| {
            asked.profile == profile && (asked.request.is_empty() || asked.request == request)
        };
        let state = self.line.lock();
        state
            .seats
            .get(&self.id)
            .is_some_and(|seat| is_it(&seat.asked))
    }

    fn change<T>(&self, change: impl FnOnce(&mut Seat) -> T) -> Option<T> {
        self.line
            .change(|state| state.seats.get_mut(&self.id).map(change))
    }

    /// Waits for the first turn at the model. `place` hears the place in the line at once and about
    /// each second, 1 for the next. One that was stopped by then gets none.
    pub async fn seat(&self, mut place: impl FnMut(usize)) -> Result<(), Refused> {
        let slots = self.line.slots;
        loop {
            if self.stop.is_set() {
                return Err(Refused::Stopped);
            }
            let waits = self.line.change(|state| {
                if state.is_next(self.id, slots) {
                    state.take(self.id);
                    return None;
                }
                let at = state.line.iter().position(|id| *id == self.id);
                Some(at.map_or(0, |at| at + 1))
            });
            let Some(at) = waits else {
                return Ok(());
            };
            place(at);
            let next = |state: &mut State| state.is_next(self.id, slots).then_some(());
            tokio::select! {
                () = self.stop.wait() => {}
                _ = timeout(PLACE_TOLD, self.line.until(None, next)) => {}
            }
        }
    }

    /// Its place at the model, for those who ask the model for it.
    pub fn calls(&self) -> Calls {
        Calls {
            line: self.line.clone(),
            id: self.id,
        }
    }

    /// Asks for a turn at the model, before each call after the first.
    pub fn want(&self) {
        self.calls().want();
    }

    /// Waits for the turn that was asked for.
    pub async fn turn(&self) {
        self.calls().turn().await;
    }

    /// How many are before it, once that is not `told` any more.
    pub async fn moved(&self, told: Option<usize>) -> usize {
        self.calls().moved(told).await
    }

    /// Gives the turn back.
    pub fn done(&self) {
        self.change(|seat| {
            seat.holds = false;
            seat.is_ready = false;
        });
    }

    /// Gives back the turn, or the place in the line for one: the request makes no more calls.
    pub fn leaves(&self) {
        self.calls().leaves();
    }

    /// The reply is sent: the account's next request may follow in a moment.
    pub fn ends(&self) {
        self.change(|seat| seat.is_ending = true);
    }

    /// The run made its last event: a stop that names its chat means another one.
    pub fn over(&self) {
        self.change(|seat| seat.is_over = true);
    }

    pub fn told(&self) -> Told {
        let state = self.line.lock();
        let seat = state.seats.get(&self.id);
        seat.map_or_else(Told::default, |seat| seat.told)
    }

    /// Notes that a tool runs, or that it ended. A stop that waits for the tools comes after the last.
    pub fn tool(&self, id: u64, runs: bool) {
        self.change(|seat| {
            if runs {
                seat.tools.insert(id);
                return;
            }
            seat.tools.remove(&id);
            if seat.settles && seat.tools.is_empty() {
                seat.stop.set();
            }
        });
    }
}

impl Calls {
    /// Asks for a turn at the model, before each call after the first.
    pub fn want(&self) {
        self.line.change(|state| {
            let Some(seat) = state.seats.get_mut(&self.id) else {
                return;
            };
            if seat.holds {
                seat.is_ready = true; // the first turn was kept while the worker started
            } else if !seat.wants {
                seat.wants = true;
                state.line.push_back(self.id);
            }
        });
    }

    /// Waits for the turn that was asked for.
    pub async fn turn(&self) {
        let slots = self.line.slots;
        let given = self.line.until(None, |state| {
            let seat = state.seats.get_mut(&self.id)?;
            if seat.is_ready {
                seat.is_ready = false;
                return Some(());
            }
            let is_next = seat.wants && state.is_next(self.id, slots);
            is_next.then(|| state.take(self.id))
        });
        given.await;
        self.line.changed.notify_waiters();
    }

    /// How many are before it, once that is not `told` any more.
    pub async fn moved(&self, told: Option<usize>) -> usize {
        let moved = self.line.until(None, |state| {
            let at = state.line.iter().position(|id| *id == self.id);
            at.filter(|at| Some(*at) != told)
        });
        moved.await.unwrap_or(0) // it waits without an end, so there is always one
    }

    /// Gives back the turn, or the place in the line for one: the request makes no more calls.
    pub fn leaves(&self) {
        self.line.change(|state| {
            state.line.retain(|id| *id != self.id);
            if let Some(seat) = state.seats.get_mut(&self.id) {
                seat.holds = false;
                seat.is_ready = false;
                seat.wants = false;
            }
        });
    }
}

impl calls::Turns for Calls {
    fn want(&self) {
        self.want();
    }

    fn turn(&self) -> Later<'_, ()> {
        Box::pin(self.turn())
    }

    fn leaves(&self) {
        self.leaves();
    }
}

impl Turns for Calls {
    fn ahead(&self, told: Option<usize>) -> Later<'_, usize> {
        Box::pin(self.moved(told))
    }
}

impl Drop for Ticket {
    fn drop(&mut self) {
        self.line.change(|state| {
            state.line.retain(|id| *id != self.id);
            state.active.retain(|id| *id != self.id);
            state.seats.remove(&self.id);
        });
    }
}

impl Drop for Editing {
    fn drop(&mut self) {
        self.line
            .change(|state| state.editing.remove(&self.profile));
    }
}

impl Idle {
    /// Waits until someone else needs the model.
    pub async fn is_needed(&self) {
        let needed = |state: &mut State| (!state.line.is_empty()).then_some(());
        self.0.until(None, needed).await;
    }
}

impl Drop for Idle {
    fn drop(&mut self) {
        self.0.change(|state| state.names_chat = false);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn asked(profile: &str, request: &str, chat: &str) -> Asked {
        Asked {
            profile: profile.to_owned(),
            request: request.to_owned(),
            session: format!("{profile}'s browser"),
            chat: chat.to_owned(),
        }
    }

    async fn run(line: &Arc<Line>, profile: &str, request: &str, chat: &str) -> Ticket {
        match line.admit(asked(profile, request, chat), true).await {
            Ok(ticket) => ticket,
            Err(why) => panic!("{why:?}"),
        }
    }

    async fn refused(line: &Arc<Line>, profile: &str, request: &str, chat: &str) -> Refused {
        match line.admit(asked(profile, request, chat), true).await {
            Ok(_) => panic!("it is refused"),
            Err(why) => why,
        }
    }

    async fn is_ready(waited: impl Future) -> bool {
        timeout(Duration::from_millis(1), waited).await.is_ok()
    }

    #[tokio::test(start_paused = true)]
    async fn requests_get_the_model_in_the_order_they_came() {
        let line = Line::new(1);
        let one = run(&line, "a", "1", "x").await;
        let two = run(&line, "b", "2", "y").await;
        let three = run(&line, "c", "3", "z").await;
        one.seat(|_| ()).await.unwrap();
        let mut places = Vec::new();
        assert!(!is_ready(two.seat(|_| ())).await);
        let waited = three.seat(|at| places.push(at));
        assert!(timeout(Duration::from_millis(2500), waited).await.is_err());
        assert_eq!(places, [2, 2, 2]); // at once, then each second
        let shown = |running, waiting, place, is_running| Shown {
            slots: 1,
            running,
            waiting,
            place,
            is_running,
        };
        assert_eq!(line.shown("a"), shown(1, 2, 0, true));
        assert_eq!(line.shown("c"), shown(1, 2, 2, false));
        assert_eq!(line.shown("nobody"), shown(1, 2, 0, false));
        drop(two); // whoever leaves gives the place up
        assert_eq!(line.shown("c").place, 1);
        drop(one);
        three.seat(|_| ()).await.unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn the_turn_goes_round_between_the_calls_of_a_request() {
        let line = Line::new(1);
        let one = run(&line, "a", "1", "x").await;
        let two = run(&line, "b", "2", "y").await;
        one.seat(|_| ()).await.unwrap();
        one.want();
        one.turn().await; // the first turn was kept for it
        assert!(!is_ready(two.seat(|_| ())).await);
        one.done();
        one.want();
        assert_eq!(one.moved(None).await, 1);
        two.seat(|_| ()).await.unwrap();
        assert!(!is_ready(one.turn()).await);
        two.done();
        one.turn().await;
        one.want(); // it has the turn: asking again gives that one
        one.turn().await;
        assert_eq!(line.shown("a").waiting, 0);
        assert!(line.holds("b"));
    }

    #[tokio::test(start_paused = true)]
    async fn a_request_that_makes_no_more_calls_gives_its_turn_back() {
        let line = Line::new(1);
        let one = run(&line, "a", "1", "x").await;
        let two = run(&line, "b", "2", "y").await;
        one.seat(|_| ()).await.unwrap();
        one.leaves(); // in the middle of a call
        assert!(is_ready(two.seat(|_| ())).await);
        one.want();
        one.leaves(); // as it waits for the next
        two.done();
        assert_eq!(line.shown("a").waiting, 0);
        assert!(line.holds("a"), "its reply is not over");
    }

    #[tokio::test(start_paused = true)]
    async fn a_request_that_is_stopped_by_then_gets_no_turn() {
        let line = Line::new(1);
        let one = run(&line, "a", "1", "x").await;
        assert!(line.stop("a", "1", "", Manner::default()));
        assert_eq!(one.seat(|_| ()).await, Err(Refused::Stopped));
        assert_eq!(line.shown("a").running, 0);
    }

    #[tokio::test(start_paused = true)]
    async fn an_account_has_one_request_and_none_while_its_files_change() {
        let line = Line::new(2);
        let one = run(&line, "a", "1", "x").await;
        let elsewhere = Refused::Elsewhere("x".to_owned());
        assert_eq!(refused(&line, "a", "2", "y").await, elsewhere);
        assert_eq!(refused(&line, "a", "2", "x").await, Refused::Busy);
        assert!(line.edit("a").is_err());
        one.over(); // its last event is made, and it has not let go
        assert_eq!(refused(&line, "a", "2", "y").await, Refused::Busy);
        drop(one);
        let Ok(editing) = line.edit("a") else {
            panic!("nothing runs");
        };
        assert!(line.edit("a").is_err());
        assert_eq!(refused(&line, "a", "2", "y").await, Refused::Busy);
        run(&line, "b", "3", "x").await;
        drop(editing);
        run(&line, "a", "2", "y").await;
    }

    #[tokio::test(start_paused = true)]
    async fn the_next_message_waits_for_a_reply_that_is_letting_go() {
        let line = Line::new(1);
        let one = run(&line, "a", "1", "x").await;
        one.seat(|_| ()).await.unwrap();
        one.over();
        one.ends();
        let next = line.admit(asked("a", "2", "x"), true);
        tokio::pin!(next);
        assert!(!is_ready(&mut next).await);
        drop(one);
        assert!(next.await.is_ok());
        let slow = run(&line, "b", "3", "x").await;
        slow.ends();
        let began = Instant::now();
        assert_eq!(refused(&line, "b", "4", "x").await, Refused::Busy);
        assert!(began.elapsed() >= LET_GO);
    }

    #[tokio::test(start_paused = true)]
    async fn a_full_line_takes_no_more() {
        let line = Line::new(1);
        let first = run(&line, "first", "0", "").await;
        first.seat(|_| ()).await.unwrap();
        let mut waiting = Vec::new();
        for at in 0..LONGEST_LINE {
            waiting.push(run(&line, &format!("p{at}"), "1", "").await);
        }
        assert_eq!(refused(&line, "late", "1", "").await, Refused::Busy);
        first.done();
        waiting[0].seat(|_| ()).await.unwrap();
        first.want(); // one that goes on takes no place of a new one
        run(&line, "late", "1", "").await;
    }

    #[tokio::test(start_paused = true)]
    async fn a_stop_ends_only_what_it_names() {
        let line = Line::new(1);
        let one = run(&line, "a", "1", "x").await;
        one.seat(|_| ()).await.unwrap();
        let two = run(&line, "b", "2", "x").await;
        let plainly = Manner::default();
        assert!(!line.stop("a", "2", "", plainly));
        assert!(!line.stop("a", "", "y", plainly));
        assert!(!one.stop.is_set() && !two.stop.is_set());
        let waits = two.seat(|_| ());
        tokio::pin!(waits);
        assert!(!is_ready(&mut waits).await);
        assert!(line.stop("b", "", "x", plainly));
        assert_eq!(waits.await, Err(Refused::Stopped));
        assert!(!one.stop.is_set());
        assert!(two.told().asked && !two.told().replaced);
        one.over();
        assert!(!line.stop("a", "", "x", plainly)); // it is the next one's chat now
        let replaces = Manner {
            replaces: true,
            ..plainly
        };
        assert!(line.stop("a", "1", "", replaces));
        assert!(one.told().asked && one.told().replaced);
    }

    #[tokio::test(start_paused = true)]
    async fn a_stop_that_came_early_waits_a_minute_for_its_request() {
        let line = Line::new(1);
        let plainly = Manner::default();
        assert!(!line.stop("a", "1", "", plainly));
        assert!(!line.stop("a", "2", "", plainly));
        drop(run(&line, "b", "1", "x").await); // another account's
        assert_eq!(refused(&line, "a", "1", "x").await, Refused::Stopped);
        drop(run(&line, "a", "1", "x").await); // it is used up
        tokio::time::advance(STOP_KEPT).await;
        drop(run(&line, "a", "2", "x").await);
        for at in 0..=STOPS_KEPT {
            line.stop("a", &at.to_string(), "", plainly);
        }
        drop(run(&line, "a", "0", "x").await);
        assert_eq!(refused(&line, "a", "1", "x").await, Refused::Stopped);
    }

    #[tokio::test(start_paused = true)]
    async fn a_stop_that_settles_comes_after_the_last_tool() {
        let line = Line::new(1);
        let one = run(&line, "a", "1", "x").await;
        let settles = Manner {
            settles: true,
            replaces: true,
        };
        one.tool(1, true);
        one.tool(2, true);
        one.tool(2, false);
        assert!(line.stop("a", "1", "", settles));
        one.tool(3, true);
        one.tool(1, false);
        assert!(!one.stop.is_set());
        one.tool(3, false);
        assert!(one.stop.is_set());
        drop(one);
        let two = run(&line, "a", "2", "x").await;
        assert!(line.stop("a", "2", "", settles)); // no tool runs
        assert!(two.stop.is_set());
    }

    #[tokio::test(start_paused = true)]
    async fn a_sign_out_ends_what_that_browser_began() {
        let line = Line::new(2);
        let one = run(&line, "a", "1", "x").await;
        line.stop_session("a", "");
        line.stop_session("a", "another");
        line.stop_session("b", "a's browser");
        assert!(!one.stop.is_set());
        line.stop_session("a", "a's browser");
        assert!(one.stop.is_set() && one.told().signed_out && !one.told().asked);
        let two = run(&line, "b", "2", "x").await;
        let calls = [
            run(&line, "b:cli", "3", "x").await,
            run(&line, "b:filter:1", "4", "x").await,
            run(&line, "bb", "5", "x").await,
        ];
        line.stop_profile("b");
        assert!(two.stop.is_set() && calls.iter().all(|call| !call.stop.is_set()));
        line.stop_account("b");
        assert_eq!(calls.map(|call| call.stop.is_set()), [true, true, false]);
        assert_eq!(two.told(), Told::default());
    }

    #[tokio::test(start_paused = true)]
    async fn a_restart_keeps_what_nobody_stopped() {
        let line = Line::new(1);
        let one = run(&line, "a", "1", "x").await;
        one.seat(|_| ()).await.unwrap();
        let two = run(&line, "b", "2", "y").await;
        let three = run(&line, "c", "3", "z").await;
        line.stop("c", "3", "", Manner::default());
        let over = run(&line, "d", "4", "z").await;
        over.over();
        let mut cut: Vec<_> = line.drain().into_iter().map(|run| run.request).collect();
        cut.sort();
        assert_eq!(cut, ["1", "2"]);
        assert!(one.told().cut && two.told().cut && !three.told().cut && !over.told().cut);
        assert_eq!(two.seat(|_| ()).await, Err(Refused::Stopped)); // it waited in the line
        assert_eq!(refused(&line, "e", "5", "x").await, Refused::Draining);
        assert!(line.is_draining());
    }

    #[tokio::test(start_paused = true)]
    async fn a_title_takes_the_model_only_while_nobody_wants_it() {
        let line = Line::new(1);
        let (never, soon) = (Stop::default(), || Instant::now() + Duration::from_secs(5));
        let one = run(&line, "a", "1", "x").await;
        one.seat(|_| ()).await.unwrap();
        assert!(line.idle(soon(), &never).await.is_none());
        one.done(); // it works on without the model
        let idle = line.idle(soon(), &never).await.unwrap();
        assert!(line.idle(soon(), &never).await.is_none()); // one at a time
        assert!(!is_ready(idle.is_needed()).await);
        one.want();
        idle.is_needed().await;
        assert!(!is_ready(one.turn()).await); // the title has not let go yet
        drop(idle);
        one.turn().await;
        let stop = Stop::default();
        let waits = line.idle(soon(), &stop);
        tokio::pin!(waits);
        assert!(!is_ready(&mut waits).await);
        stop.set();
        assert!(waits.await.is_none());
    }

    #[tokio::test]
    async fn hundreds_who_wait_all_get_their_turn_and_soon() {
        const MANY: usize = 400;
        let line = Line::new(1);
        let began = Instant::now();
        let mut all = tokio::task::JoinSet::new();
        for at in 0..MANY {
            let line = Arc::clone(&line);
            all.spawn(async move {
                // The line for a first turn is short: the rest come as those before them leave.
                loop {
                    match line.admit(asked(&format!("p{at}"), "1", ""), true).await {
                        Ok(ticket) => {
                            ticket.seat(|_| ()).await.unwrap();
                            ticket.done();
                            ticket.want();
                            ticket.turn().await;
                            return;
                        }
                        Err(why) => assert_eq!(why, Refused::Busy),
                    }
                    line.changed.notified().await;
                }
            });
        }
        let done = timeout(Duration::from_secs(20), async {
            while let Some(done) = all.join_next().await {
                done.unwrap();
            }
        });
        done.await.expect("nobody is left waiting");
        println!("{MANY} requests took {:?}", began.elapsed());
        assert_eq!(line.shown("p1").running, 0);
    }
}
