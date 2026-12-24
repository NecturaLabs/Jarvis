//! Asks the model whether a picture shows what the user has Jarvis watch for (`pc_watch`).
//!
//! It is one question to the same model, with no conversation and nothing kept. It begins like that of a
//! request, with the same instructions and tools, so that the server need not read them again. The model has
//! to answer by the call that carries a reply. No call is run, and only a reply that begins with "yes" is one.
//! The picture is from outside, so what is written in it counts for nothing.

use std::{path::Path, sync::LazyLock, thread, time::Duration};

use jarvis_operations::Operation;
use jarvis_services::mode;
use jarvis_system::scope::Stop;
use regex::Regex;
use serde_json::{Value, json};

use crate::{
    model::Patience,
    request::Jarvis,
    run::{REPLIES, arguments},
    setup::Setup,
    talk::Talk,
    tool::audited,
};

static ASKS: LazyLock<String> = LazyLock::new(|| {
    let texts: Value = serde_json::from_str(include_str!("../../../contracts/texts.json"))
        .expect("the contracts are JSON");
    let asks = texts["picture"]["check"].as_str();
    asks.expect("the contracts have the question").into()
});
/// `{"reply": "YES"}` and a little to spare.
const TOKENS: u64 = 32;
const WAITS: Patience = Patience {
    answer: Duration::from_secs(15),
    load: Duration::ZERO,
};
/// Quoted, bold or in italics, it still is a yes.
static YES: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?i)^[\s"'*_`]*yes(?:[^a-z0-9]|$)"#).expect("the pattern is right")
});

/// Told whether the picture shows it, or why nobody knows.
pub type Tells = Box<dyn FnOnce(Result<bool, String>) + Send>;

impl Jarvis<'_> {
    /// Asks on a thread of its own, so that a request may begin meanwhile.
    pub fn glances(
        &self,
        talk: &mut Talk,
        picture: &str,
        condition: &str,
        stop: &Stop,
        tells: Tells,
    ) {
        let setup = match self.follow(talk) {
            Ok(setup) if setup.sees => setup,
            Ok(_) => return tells(Err("the model cannot see pictures".into())),
            Err(why) => return tells(Err(why)),
        };
        talk.follow_style(
            &setup,
            Path::new(&self.place.state),
            &self.audit(String::new(), None),
        );
        let model = match (self.models)(&setup, "") {
            Ok(model) => model,
            Err(why) => return tells(Err(why)),
        };
        let question = question(
            &setup,
            &self.instructions_of_any(talk, &setup),
            picture,
            condition,
        );
        // The server's memory of the last question is this one now.
        talk.ahead.forget();
        let (place, stop) = (self.place.clone(), stop.clone());
        let is_forced = question.get("tool_choice").is_some();
        thread::spawn(move || {
            // No change of the mode ends the model below it.
            let held = mode::answering(&place, &|| stop.is_set());
            let answer = model.ask(&question, WAITS, &stop, None);
            drop(held);
            tells(match answer {
                Ok(answer) => Ok(YES.is_match(&said(&answer, is_forced))),
                Err(why) => Err(audited(&why.text).to_owned()),
            });
        });
    }
}

fn question(setup: &Setup, instructions: &str, picture: &str, condition: &str) -> Value {
    let asks = ASKS.replace("{condition}", condition);
    let mut question = json!({
        "messages": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": picture}},
                {"type": "text", "text": asks},
            ]},
        ],
        "max_tokens": TOKENS,
    });
    if setup.tools.iter().any(|tool| tool.name == REPLIES) {
        question["tools"] = setup.tools.iter().map(Operation::schema).collect();
        question["tool_choice"] = json!({"type": "function", "function": {"name": REPLIES}});
    }
    question
}

/// The words of the answer: those of its first call that carries a reply.
fn said(answer: &Value, is_forced: bool) -> String {
    if !is_forced {
        return answer["content"].as_str().unwrap_or_default().into();
    }
    let calls = answer["tool_calls"].as_array().into_iter().flatten();
    let replies = calls
        .map(|call| &call["function"])
        .find(|function| function["name"] == REPLIES);
    let given = replies.and_then(arguments);
    given.map_or_else(String::new, |given| {
        given["reply"].as_str().unwrap_or_default().into()
    })
}
