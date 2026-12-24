//! For a short time after an answer, a request needs no wake word (ADR 0078). Only speech that
//! begins in that time counts: whoever was speaking before it was not answering Jarvis.
use crate::{
    Frame, set,
    stream::{FINAL_TIMEOUT, MAX_TURN, Packet, Socket, error, field},
};
use serde_json::{Value, json};
use std::{
    sync::{Mutex, MutexGuard, PoisonError, atomic::AtomicBool},
    time::{Duration, Instant},
};

/// Until when a request needs no wake word. Never, to begin with.
#[derive(Default)]
pub struct FollowUp(Mutex<Time>);

#[derive(Default)]
struct Time {
    end: Option<Instant>,
    /// How much of it was left as the last request without the wake word began.
    left: Duration,
}

impl FollowUp {
    fn time(&self) -> MutexGuard<'_, Time> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }
    /// From now on for this long.
    pub fn allow(&self, length: Duration) {
        *self.time() = Time {
            end: Instant::now().checked_add(length),
            left: Duration::ZERO,
        };
    }
    pub fn end(&self) {
        *self.time() = Time::default();
    }
    pub fn allowed(&self) -> bool {
        self.time().end.is_some_and(|end| Instant::now() < end)
    }
    /// A request took the time. Its words began then.
    pub(crate) fn took(&self, began: Instant) {
        let mut time = self.time();
        if let Some(end) = time.end.take() {
            time.left = end.saturating_duration_since(began);
        }
    }
    /// That was no request: what it left of the time goes on.
    pub fn give_back(&self) {
        let mut time = self.time();
        let left = std::mem::take(&mut time.left);
        if time.end.is_none() && !left.is_zero() {
            time.end = Instant::now().checked_add(left);
        }
    }
}

/// How the words of a follow-up are heard: a connection of its own that writes down one request.
pub(crate) struct Direct<'a, S> {
    pub when: &'a FollowUp,
    pub connect: &'a mut dyn FnMut() -> Result<S, String>,
}

/// A follow-up that is being said.
pub(crate) struct Said<S> {
    socket: S,
    pub began: Instant,
    /// The server stops listening by itself when the speaker does.
    open: bool,
}

impl<S: Socket> Said<S> {
    /// Begin with what was heard just before the speech was noticed.
    pub fn begin(
        mut socket: S,
        recent: impl IntoIterator<Item = Frame>,
        cancel: &AtomicBool,
    ) -> Result<Self, String> {
        for frame in recent {
            socket.send(Packet::Audio(&frame), cancel)?;
        }
        Ok(Self {
            socket,
            began: Instant::now(),
            open: true,
        })
    }

    pub fn hear(&mut self, frame: &Frame, cancel: &AtomicBool) {
        // The server may have closed already, with the words still to be read.
        self.open = self.open && self.socket.send(Packet::Audio(frame), cancel).is_ok();
    }

    /// What came of it, once it is over: nothing if no words were made out.
    pub fn poll(&mut self, cancel: &AtomicBool) -> Option<Option<Value>> {
        let event = self.socket.poll(cancel);
        if set(cancel) {
            return Some(None);
        }
        let last = |event: &Value| matches!(event["type"].as_str(), Some("final" | "error"));
        let event = match event {
            Ok(Some(event)) if last(&event) => event,
            Err(why) => json!({"type":"error","error":why}),
            // Whatever else the server says does not make the time longer.
            Ok(_) if self.began.elapsed() < MAX_TURN + FINAL_TIMEOUT => return None,
            Ok(_) => json!({"type":"error","error":"Timed out waiting for the final transcript."}),
        };
        if event["type"] == "error" {
            return Some(Some(json!({"type":"error","error":error(&event)})));
        }
        let text = field(&event, "text");
        let words = || json!({"type":"final","text":text,"follow_up":true});
        Some((!text.is_empty()).then(words))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        Sound,
        stream::Wake,
        vad::{Detector, Gate},
    };
    use std::{
        cell::RefCell,
        collections::VecDeque,
        rc::Rc,
        sync::{atomic::Ordering, mpsc},
    };

    struct Loud;
    impl Detector for Loud {
        fn score(&mut self, frame: &Frame) -> Result<f32, String> {
            Ok(if frame[0] >= 100 { 1. } else { 0. })
        }
        fn reset(&mut self) {}
    }

    /// One frame of sound arrives before each look at the connection to the wake word.
    #[derive(Default)]
    struct Line {
        replies: VecDeque<Value>,
        heard: Rc<RefCell<Vec<u8>>>,
        sound: Option<(mpsc::Sender<Frame>, VecDeque<u8>)>,
        /// The time begins before this frame.
        begins: Option<(usize, Rc<FollowUp>)>,
        polls: usize,
        /// How many frames go through before the other side has closed.
        takes: Option<usize>,
    }
    impl Socket for Line {
        fn send(&mut self, packet: Packet<'_>, _: &AtomicBool) -> Result<(), String> {
            if let Packet::Audio(frame) = packet {
                let mut heard = self.heard.borrow_mut();
                if self.takes.is_some_and(|most| heard.len() >= most) {
                    return Err("closed".into());
                }
                heard.push(frame[0]);
            }
            Ok(())
        }
        fn poll(&mut self, cancel: &AtomicBool) -> Result<Option<Value>, String> {
            if let Some((at, when)) = &self.begins
                && *at == self.polls
            {
                when.allow(Duration::from_secs(60));
            }
            self.polls += 1;
            if let Some((tx, sound)) = &mut self.sound {
                let Some(level) = sound.pop_front() else {
                    cancel.store(true, Ordering::Release);
                    return Ok(None);
                };
                tx.send([level; 1024]).unwrap();
            }
            Ok(self.replies.pop_front().filter(|reply| !reply.is_null()))
        }
    }

    struct Heard {
        wake: Vec<u8>,
        direct: Vec<u8>,
        events: Vec<Value>,
        connected: usize,
    }
    /// Hear these levels, of which 100 and more are speech.
    fn hear(
        when: &Rc<FollowUp>,
        levels: &[u8],
        wake_says: Vec<Value>,
        direct: impl FnMut() -> Result<Line, String>,
    ) -> Heard {
        hear_as(when, None, levels, wake_says, direct)
    }
    fn hear_as(
        when: &Rc<FollowUp>,
        begins: Option<usize>,
        levels: &[u8],
        wake_says: Vec<Value>,
        mut direct: impl FnMut() -> Result<Line, String>,
    ) -> Heard {
        let gate = Gate::new(&json!({"pre_roll_s":0.064, "hangover_s":0.064})).unwrap();
        let apps = ["call".to_owned()];
        let mut wake = Wake::new(Loud, gate, Sound::Apps(&apps));
        let (tx, rx) = mpsc::channel();
        let mut line = Line {
            replies: wake_says.into(),
            sound: Some((tx, levels.iter().copied().collect())),
            begins: begins.map(|at| (at, when.clone())),
            ..Line::default()
        };
        let direct_heard = Rc::new(RefCell::new(vec![]));
        let (mut connected, mut events) = (0, vec![]);
        let mut connect = || {
            connected += 1;
            let mut line = direct()?;
            line.heard = direct_heard.clone();
            Ok(line)
        };
        let direct = Direct {
            when,
            connect: &mut connect,
        };
        let cancel = AtomicBool::new(false);
        wake.listen(&mut line, &rx, Some(direct), &cancel, &mut |event| {
            events.push(event)
        })
        .unwrap();
        Heard {
            wake: line.heard.take(),
            direct: direct_heard.take(),
            events,
            connected,
        }
    }
    fn says(events: Vec<Value>) -> impl FnMut() -> Result<Line, String> {
        move || {
            Ok(Line {
                replies: events.clone().into(),
                ..Line::default()
            })
        }
    }
    fn open() -> Rc<FollowUp> {
        let when = Rc::new(FollowUp::default());
        when.allow(Duration::from_secs(60));
        when
    }

    #[test]
    fn speech_after_an_answer_needs_no_wake_word() {
        let said = vec![Value::Null, json!({"type":"ready"}), Value::Null];
        let said = [said, vec![json!({"type":"final","text":" and tomorrow? "})]].concat();
        let heard = hear(&open(), &[1, 2, 100, 101, 3, 102, 4, 5], vec![], says(said));
        assert_eq!(heard.connected, 1);
        // What came just before it is part of it, and nothing of it goes to the wake word.
        assert_eq!(heard.direct, [2, 100, 101, 3, 102]);
        assert!(heard.wake.is_empty(), "{:?}", heard.wake);
        let words = json!({"type":"final","text":"and tomorrow?","follow_up":true});
        assert_eq!(heard.events, [words]);
    }

    #[test]
    fn without_an_answer_before_it_or_after_the_time_only_the_wake_word_counts() {
        let over = FollowUp::default();
        over.allow(Duration::ZERO);
        let ended = open();
        ended.end();
        for when in [Rc::default(), Rc::new(over), ended] {
            let heard = hear(&when, &[1, 100, 101, 2], vec![], says(vec![]));
            assert_eq!(heard.connected, 0);
            assert_eq!(heard.wake, [1, 100, 101, 2]);
        }
    }

    #[test]
    fn what_was_no_request_gives_back_only_what_it_left_of_the_time() {
        let when = open();
        let said = vec![json!({"type":"final","text":"the train leaves at nine"})];
        hear(&when, &[1, 100, 101, 2], vec![], says(said));
        assert!(!when.allowed(), "one answer, one request");
        when.give_back();
        assert!(when.allowed());
        when.took(Instant::now() + Duration::from_secs(59));
        when.give_back();
        let left = when.time().end.unwrap() - Instant::now();
        assert!(left <= Duration::from_secs(1), "{left:?}");
        // A request that began as the time was over leaves nothing, and what ended stays so.
        when.took(Instant::now() + Duration::from_secs(60));
        when.give_back();
        assert!(!when.allowed());
        when.allow(Duration::from_secs(60));
        when.took(Instant::now());
        when.end();
        when.give_back();
        assert!(!when.allowed());
    }

    #[test]
    fn who_was_already_speaking_does_not_answer_jarvis() {
        let when = Rc::new(FollowUp::default());
        let levels = [100, 101, 102, 1, 2, 3, 103, 104];
        let heard = hear_as(&when, Some(2), &levels, vec![], says(vec![Value::Null; 9]));
        // The answer ended at 102. That speech goes on as before, and the next is a follow-up.
        assert_eq!(heard.wake, [100, 101, 102, 1, 2]);
        assert_eq!(heard.direct, [3, 103, 104]);
    }

    #[test]
    fn a_follow_up_that_cannot_be_heard_is_told_and_listening_goes_on() {
        let refused = || Err("busy".to_owned());
        let heard = hear(&open(), &[100, 1, 2, 3], vec![], refused);
        assert_eq!(heard.events, [json!({"type":"error","error":"busy"})]);
        for (said, told) in [
            (json!({"type":"final","text":"  "}), None),
            (json!({"type":"error","error":"unclear"}), Some("unclear")),
        ] {
            let heard = hear(&open(), &[100, 1, 2, 3, 4], vec![], says(vec![said]));
            let told: Vec<_> = told
                .map(|why| json!({"type":"error","error":why}))
                .into_iter()
                .collect();
            assert_eq!(heard.events, told);
            assert_eq!(heard.connected, 1);
        }
    }

    #[test]
    fn words_that_wait_in_a_closed_connection_are_still_read() {
        let closed = || {
            let last = json!({"type":"final","text":"stop"});
            Ok(Line {
                replies: vec![Value::Null, Value::Null, Value::Null, last].into(),
                takes: Some(2),
                ..Line::default()
            })
        };
        let heard = hear(&open(), &[100, 101, 102, 103, 104, 105], vec![], closed);
        assert_eq!(heard.direct.len(), 2);
        assert_eq!(heard.events[0]["text"], "stop");
        assert_eq!(heard.events.len(), 1);
        // Whoever goes on speaking has not asked a second time.
        assert_eq!(heard.connected, 1);
    }

    #[test]
    fn a_follow_up_ends_in_time_though_the_server_keeps_talking() {
        let busy = Line {
            replies: vec![json!({"type":"ready"}); 3].into(),
            ..Line::default()
        };
        let go = AtomicBool::new(false);
        let mut said = Said::begin(busy, [], &go).unwrap();
        assert!(said.poll(&go).is_none());
        said.began = Instant::now()
            .checked_sub(MAX_TURN + FINAL_TIMEOUT)
            .unwrap();
        let over = said.poll(&go).expect("the time is over").unwrap();
        assert_eq!(over["type"], "error");
    }

    #[test]
    fn the_wake_word_takes_over_from_a_follow_up() {
        // It was said just before the time began, and the server finds it a little later.
        let when = Rc::new(FollowUp::default());
        let mut server = vec![Value::Null; 5];
        server.push(json!({"type":"wake","phrase":"hey jarvis"}));
        server.push(Value::Null);
        server.push(json!({"type":"final","text":"stop that"}));
        let levels = [100, 1, 2, 101, 102, 103, 104, 3];
        let late = says(
            [
                vec![Value::Null; 4],
                vec![json!({"type":"final","text":"x"})],
            ]
            .concat(),
        );
        let heard = hear_as(&when, Some(3), &levels, server, late);
        assert_eq!(heard.direct, [101, 102]);
        assert_eq!(heard.wake, [100, 1, 2, 103, 104]);
        let wake = json!({"type":"wake","phrase":"hey jarvis"});
        let words = json!({"type":"final","text":"stop that"});
        assert_eq!(heard.events, [wake, words]);
    }
}
