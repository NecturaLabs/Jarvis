//! How often a request may still look something up on the web (`[chat] max_lookups`): `Lookups` of
//! `webchat/engine_scope.py` in Rust.

use std::sync::{Mutex, MutexGuard, PoisonError};

use serde::Deserialize as _;
use serde_json::{Map, Value, json};

use super::start::Budgets;

/// What stands in the place of a budget that a thorough look lifts.
const LIFTED: u64 = 1_000_000;

/// Asked from the checks of the engine's own tools, too.
pub struct Lookups {
    /// 0: no limit.
    most: u64,
    /// Of a request that asked for a thorough look. 0: no limit then.
    deep: u64,
    /// What that request gets on top, in seconds, and in steps and calls.
    more: (u64, u64),
    state: Mutex<State>,
}

#[derive(Clone, Copy, Default)]
struct State {
    done: u64,
    is_thorough: bool,
}

impl Lookups {
    /// `kept` is what a checkpoint says of them.
    pub fn of(budgets: &Budgets, kept: &Value) -> Self {
        let whole = |name| budgets.whole(name).unwrap_or_default();
        let (most, thorough) = (whole("max_lookups"), whole("thorough_lookups"));
        let deep = if thorough > 0 && most > 0 {
            thorough.max(most)
        } else {
            0
        };
        let more_s = budgets.seconds("thorough_seconds") - budgets.seconds("max_seconds");
        let deeper = match deep {
            0 if more_s > 0.0 => LIFTED,
            deep => deep.saturating_sub(most),
        };
        #[expect(
            clippy::cast_possible_truncation,
            clippy::cast_sign_loss,
            reason = "a day at most, and never less than nothing"
        )]
        let more_s = more_s.max(0.0) as u64;
        let (done, is_thorough) = <(u64, bool)>::deserialize(kept).unwrap_or_default();
        let state = State { done, is_thorough };
        Self {
            most,
            deep,
            more: (more_s, deeper),
            state: Mutex::new(state),
        }
    }

    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn cap(&self, state: State) -> u64 {
        if self.most > 0 && state.is_thorough {
            self.deep
        } else {
            self.most
        }
    }

    /// How many there were, once the request may only answer.
    pub fn spent(&self) -> Option<u64> {
        let state = *self.state();
        let cap = self.cap(state);
        (cap > 0 && state.done >= cap).then_some(state.done)
    }

    /// Whether those under way may be all that are left, so that the next call waits.
    pub fn may_be_last(&self, under_way: usize) -> bool {
        let state = *self.state();
        let cap = self.cap(state);
        cap > 0 && under_way > 0 && state.done + under_way as u64 >= cap
    }

    /// Counts one that brought something from the web, asked for with `args`. What the request gets on
    /// top, if it is a thorough one from now on.
    pub fn ended(&self, args: Option<&Map<String, Value>>) -> Option<Value> {
        let mut state = self.state();
        state.done += 1;
        let deepens = args.is_some_and(|args| args.get("depth").is_some_and(|it| it == "thorough"));
        if state.is_thorough || !deepens {
            return None;
        }
        state.is_thorough = true;
        let (seconds, deeper) = self.more;
        Some(json!({"seconds": seconds, "steps": deeper, "calls": deeper}))
    }

    /// The user said more, and that may be looked up anew.
    pub fn renewed(&self) {
        self.state().done = 0;
    }

    /// The most look-ups of a thorough request.
    pub fn deep(&self) -> u64 {
        self.deep
    }

    /// The calls that a thorough request got on top.
    pub fn more_calls(&self) -> u64 {
        if self.state().is_thorough {
            self.more.1
        } else {
            0
        }
    }

    /// What a checkpoint keeps, for `of`.
    pub fn kept(&self) -> Value {
        let state = *self.state();
        json!([state.done, state.is_thorough])
    }
}

#[cfg(test)]
mod tests {
    use super::{super::start::Limits, *};

    fn lookups(chat: Value, kept: Value) -> Lookups {
        let limits = Limits {
            chat: chat.as_object().cloned().unwrap(),
            ..Limits::default()
        };
        Lookups::of(&Budgets::of(&limits), &kept)
    }

    fn thorough() -> Map<String, Value> {
        let args = json!({"depth": "thorough"});
        args.as_object().cloned().unwrap()
    }

    #[test]
    fn a_thorough_request_gets_more_once() {
        let chat = json!({
            "max_lookups": 2, "thorough_lookups": 5,
            "max_seconds": 60, "thorough_seconds": 100,
        });
        let lookups = lookups(chat, Value::Null);
        assert!(!lookups.may_be_last(0));
        assert!(!lookups.may_be_last(1));
        assert!(lookups.may_be_last(2));
        assert_eq!(lookups.ended(None), None);
        assert_eq!(lookups.spent(), None);
        assert!(lookups.may_be_last(1));
        let more = json!({"seconds": 40, "steps": 3, "calls": 3});
        assert_eq!(lookups.ended(Some(&thorough())), Some(more));
        assert_eq!((lookups.spent(), lookups.deep()), (None, 5));
        for _ in 0..3 {
            assert_eq!(lookups.ended(Some(&thorough())), None);
        }
        assert_eq!(lookups.spent(), Some(5));
        assert_eq!(lookups.kept(), json!([5, true]));
    }

    #[test]
    fn without_a_limit_only_time_ends_a_thorough_request() {
        let more = |chat| {
            lookups(chat, json!([9, false]))
                .ended(Some(&thorough()))
                .unwrap()
        };
        let chat = json!({"max_lookups": 0, "thorough_lookups": 0, "max_seconds": 60, "thorough_seconds": 100});
        assert_eq!(more(chat)["steps"], LIFTED);
        let chat = json!({"max_lookups": 0, "thorough_lookups": 5, "max_seconds": 60, "thorough_seconds": 100});
        assert_eq!(more(chat)["steps"], LIFTED);
        let chat = json!({"max_lookups": 2, "thorough_lookups": 0, "max_seconds": 60, "thorough_seconds": 30});
        let lookups = lookups(chat, json!([2, false]));
        assert_eq!(lookups.spent(), Some(2));
        let more = lookups.ended(Some(&thorough())).unwrap();
        assert_eq!(more, json!({"seconds": 0, "steps": 0, "calls": 0}));
        assert_eq!(lookups.spent(), None, "it has no limit now");
    }
}
