//! The engine inside a program written in Rust: the messages of the process, without a process and
//! without lines.

use crate::{
    link::{Incoming, Link},
    messages::Message,
    request,
};
use serde_json::Value;
use std::sync::{Arc, Mutex, PoisonError, atomic::Ordering};

/// Answers one request at a time. What it asks and tells is heard on the thread of the request or
/// on one of `tell`, so who hears it only takes it down.
pub struct Engine {
    link: Arc<Link>,
    busy: Mutex<()>,
}

impl Engine {
    pub fn new(hear: impl Fn(Value) + Send + Sync + 'static) -> Self {
        Self {
            link: Link::in_memory(hear),
            busy: Mutex::default(),
        }
    }

    /// Works on a `start` until the request is over, and returns its `finish`. A second one waits.
    pub fn run(&self, start: crate::messages::Start) -> Result<Value, &'static str> {
        let _busy = self.busy.lock().unwrap_or_else(PoisonError::into_inner);
        let (request, logged) = (start.request.clone(), start.log_request.clone());
        let Some(Incoming::Start(start)) = self.link.take(Message::Start(Box::new(start)))? else {
            return Err("No start.");
        };
        // However it ends, the next request finds the engine free.
        let _closes = Closes(&self.link, &request);
        self.link.log.begin(logged.as_deref());
        let done = request::run(*start, None, &self.link);
        self.link.log.end(&done);
        Ok(done)
    }

    /// Hands it an answer, words that were added, or a stop. An error says that it fits nothing
    /// that is going on.
    pub fn tell(&self, message: Message) -> Result<(), &'static str> {
        if matches!(message, Message::Start(_) | Message::Hello { .. }) {
            return Err("A request begins with `run`.");
        }
        if let Some(message) = self.link.take(message)? {
            self.link.wakes(message);
        }
        Ok(())
    }

    /// Whether the request is to end before its time.
    pub fn stops(&self) -> bool {
        self.link.cancel.load(Ordering::Acquire)
    }
}

struct Closes<'a>(&'a Link, &'a str);

impl Drop for Closes<'_> {
    fn drop(&mut self) {
        self.0.close(self.1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::messages::Start;
    use serde_json::json;
    use std::{
        sync::mpsc::{Receiver, channel},
        time::Duration,
    };

    fn engine() -> (Arc<Engine>, Receiver<Value>) {
        let (says, said) = channel();
        let engine = Engine::new(move |message| {
            let _ = says.send(message);
        });
        (Arc::new(engine), said)
    }

    fn start(request: &str) -> Start {
        serde_json::from_value(
            json!({"request":request,"session":"s","tools":[],"mode":"yolo",
            "parts":[{"text":"When is high tide?","origin":"user"}],"effort":"none","window":32768,
            "instructions":{"system":"You are Jarvis."},
            "abilities":{"outside":"web","person":"the user"}}),
        )
        .unwrap()
    }

    fn asked(said: &Receiver<Value>) -> Value {
        loop {
            let message = said.recv_timeout(Duration::from_secs(20));
            let message = message.expect("the model is asked");
            if message["type"] == "model_call" {
                return message;
            }
        }
    }

    fn answers(request: &str, id: &Value) -> Message {
        let message = json!({"role":"assistant","content":"At noon."});
        Message::ModelResult {
            request: request.into(),
            id: id.as_str().unwrap().into(),
            response: json!({"choices":[{"message":message,"finish_reason":"stop"}]}),
        }
    }

    #[test]
    fn one_request_after_the_other_is_answered_in_this_process() {
        let (engine, said) = engine();
        for request in ["a", "b"] {
            let runs = engine.clone();
            let runs = std::thread::spawn(move || runs.run(start(request)));
            let call = asked(&said);
            assert_eq!(call["body"]["messages"][0]["content"], "You are Jarvis.");
            engine.tell(answers(request, &call["id"])).unwrap();
            let done = runs.join().unwrap().unwrap();
            assert_eq!(
                (&done["outcome"], &done["reply"]),
                (&json!("completed"), &json!("At noon."))
            );
            // What comes late is for nobody, and what never was asked fits nothing.
            assert!(engine.tell(answers(request, &call["id"])).is_ok());
            assert!(engine.tell(answers("c", &call["id"])).is_err());
        }
    }

    #[test]
    fn a_stop_ends_a_request_and_not_the_one_after_it() {
        let (engine, said) = engine();
        let runs = engine.clone();
        let stopped = std::thread::spawn(move || runs.run(start("a")));
        asked(&said);
        engine
            .tell(Message::Stop {
                request: "a".into(),
            })
            .unwrap();
        assert!(engine.stops());
        assert_eq!(stopped.join().unwrap().unwrap()["outcome"], "stopped");
        let runs = engine.clone();
        let next = std::thread::spawn(move || runs.run(start("b")));
        let call = asked(&said);
        assert!(!engine.stops());
        engine.tell(answers("b", &call["id"])).unwrap();
        assert_eq!(next.join().unwrap().unwrap()["outcome"], "completed");
    }

    #[test]
    fn what_cannot_begin_leaves_the_engine_free() {
        let (engine, said) = engine();
        let odd = Start {
            mode: "odd".into(),
            ..start("a")
        };
        assert_eq!(engine.run(odd).unwrap()["code"], "invalid_start");
        let runs = engine.clone();
        let next = std::thread::spawn(move || runs.run(start("b")));
        let call = asked(&said);
        engine.tell(answers("b", &call["id"])).unwrap();
        assert_eq!(next.join().unwrap().unwrap()["outcome"], "completed");
    }
}
