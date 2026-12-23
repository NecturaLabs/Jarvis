//! Look-ups that are answered whole (`[tools] web_answers`): `jarvis_tools_web::answers` with Python as
//! its caller.
//!
//! Python keeps the record of each conversation's links. This program asks for it when it does not know
//! the conversation, and gives it back whenever it changed, so that neither a crash nor a call that
//! Python does by itself loses one. The words of a page, the browser, the filters, the memories and the
//! pictures are asked of Python, many at once: each question has a number.

use std::sync::{Arc, Mutex};

use base64::{Engine as _, prelude::BASE64_STANDARD};
use jarvis_tools_web::{
    answers::{self, Answered, Conversation, Failure, NotShown, Said, Seen, Setting, Shown, World},
    facts::plain,
    found::Record,
    reading::{Kind, Page, Source, Unread},
    wire::Later,
};
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::sync::{OnceCell, oneshot};

use crate::{Call, Program, lock};

/// Gives the address that a call names, for a tool that opens it elsewhere.
const ADDRESS: &str = "web_address";

/// The conversation that a session has now, by the name Python gave it.
#[derive(Default)]
pub struct Now(Mutex<(String, Arc<OnceCell<Arc<Conversation>>>)>);

#[derive(Deserialize)]
struct Set {
    links: Links,
    web: Setting,
}

/// What Python knows of the conversation's links.
#[derive(Deserialize)]
struct Links {
    conversation: String,
    /// The last change of the record that it has.
    seen: u64,
    /// What it learned since, and what this program may not know.
    given: Vec<String>,
    web: bool,
    challenges: Vec<String>,
}

pub fn knows(name: &str) -> bool {
    name == ADDRESS || answers::knows(name)
}

/// Asks Python what a call needs.
struct Python {
    program: Arc<Program>,
    request: String,
    id: String,
}

/// Forgets a question that nobody waits for any more.
struct Asked<'a>(&'a Python, u64);

impl Drop for Asked<'_> {
    fn drop(&mut self) {
        lock(&self.0.program.looks).remove(&(self.0.id.clone(), self.1));
    }
}

impl Python {
    fn tell(&self, mut said: Value) {
        said["type"] = "look_up".into();
        said["request"] = (*self.request).into();
        said["id"] = (*self.id).into();
        let _ = self.program.say.send(said.into());
    }

    /// Python's answer, or null when it has none.
    async fn ask(&self, about: &str, mut asked: Value) -> Value {
        let (answer, waiting) = oneshot::channel();
        let number = self.program.next_look();
        lock(&self.program.looks).insert((self.id.clone(), number), answer);
        let _asked = Asked(self, number);
        asked["about"] = about.into();
        asked["ask"] = number.into();
        self.tell(asked);
        waiting.await.unwrap_or_default()
    }

    fn unread(why: &Value) -> Unread {
        let words = why["words"].as_str();
        let kind = match why["kind"].as_str() {
            Some("no_text") => Kind::NoText,
            Some("challenge") => Kind::Challenge,
            Some("not_sent") => Kind::NotSent,
            _ => Kind::Failed,
        };
        Unread {
            words: words.unwrap_or(plain("page", "unread")).into(),
            status: why["status"]
                .as_u64()
                .and_then(|it| it.try_into().ok())
                .unwrap_or(0),
            address: why["url"].as_str().unwrap_or_default().into(),
            kind,
        }
    }

    /// The page that Python read, whose text may take several answers: a line has an end.
    async fn page_of(&self, mut said: Value) -> Result<Page, Unread> {
        #[derive(Deserialize)]
        struct Read {
            url: String,
            title: String,
            text: String,
            image: String,
            images: Vec<(String, String)>,
        }
        let Ok(read) = Read::deserialize(said["page"].take()) else {
            return Err(Self::unread(&said["unread"]));
        };
        let mut text = read.text;
        while let Some(rest) = said["more"].as_u64() {
            said = self.ask("more", json!({ "of": rest })).await;
            let Some(more) = said["text"].as_str() else {
                return Err(Self::unread(&Value::Null));
            };
            text.push_str(more);
        }
        Ok(Page {
            address: read.url,
            title: read.title,
            text,
            image: read.image,
            images: read.images,
        })
    }
}

fn given(source: Source) -> Value {
    match source {
        Source::Here(fetched) => json!({
            "url": fetched.address,
            "kind": fetched.kind,
            "content_type": fetched.content_type,
            "data": BASE64_STANDARD.encode(fetched.data),
        }),
        Source::Elsewhere(address) => json!({"url": address, "data": null}),
    }
}

fn why(said: &Value, name: &str) -> Option<String> {
    said[name].as_str().map(str::to_owned)
}

impl World for Python {
    fn page(&self, source: Source) -> Later<'_, Result<Page, Unread>> {
        Box::pin(async move {
            let said = self.ask("page", given(source)).await;
            self.page_of(said).await
        })
    }

    fn browse<'a>(&'a self, address: &'a str) -> Later<'a, Result<Page, Unread>> {
        Box::pin(async move {
            let said = self.ask("browse", json!({ "url": address })).await;
            self.page_of(said).await
        })
    }

    fn reaches<'a>(&'a self, addresses: &'a [String]) -> Later<'a, Vec<String>> {
        Box::pin(async move {
            let said = self.ask("reaches", json!({ "addresses": addresses })).await;
            let whys: Option<Vec<String>> = Deserialize::deserialize(&said["why"]).ok();
            let whys = whys.filter(|whys| whys.len() == addresses.len());
            // Nobody said yes.
            whys.unwrap_or_else(|| vec![plain("page", "unreachable").into()])
        })
    }

    fn memories<'a>(&'a self, query: &'a str) -> Later<'a, Option<Vec<String>>> {
        Box::pin(async move {
            let said = self.ask("memories", json!({ "query": query })).await;
            Deserialize::deserialize(&said["kept"]).ok()
        })
    }

    fn see(&self, picture: Seen) -> Later<'_, Result<(u64, u64), String>> {
        Box::pin(async move {
            let mut asked = given(picture.source);
            asked["number"] = picture.number.into();
            asked["name"] = picture.name.into();
            asked["at_full_size"] = picture.at_full_size.into();
            let said = self.ask("see", asked).await;
            let size: Option<(u64, u64)> = Deserialize::deserialize(&said["size"]).ok();
            size.ok_or_else(|| why(&said, "why").unwrap_or_default())
        })
    }

    fn show<'a>(&'a self, title: &'a str, source: Source) -> Later<'a, Result<Shown, NotShown>> {
        Box::pin(async move {
            let mut asked = given(source);
            asked["title"] = title.into();
            let said = self.ask("show", asked).await;
            if let Ok(shown) = Shown::deserialize(&said["shown"]) {
                return Ok(shown);
            }
            Err(if let Some(why) = why(&said, "unfetched") {
                NotShown::Unfetched(why)
            } else if let Some(why) = why(&said, "unkept") {
                NotShown::Unkept(why)
            } else {
                NotShown::Unfit(why(&said, "unfit").unwrap_or_default())
            })
        })
    }
}

fn answer(said: Result<Said, Failure>, engines: &[Value]) -> Value {
    let (mut answer, from_web) = match said {
        Ok(said) => (json!(said), said.from_web),
        Err(failure) => (json!(failure), failure.from_web),
    };
    answer["ok"] = answer["cause"].is_null().into();
    answer["origin"] = if from_web { "web" } else { "tool" }.into();
    answer["engines"] = engines.into();
    answer
}

/// Adds the record of the links to an answer, when it changed since `seen`. The change it has then.
fn with_links(answer: &mut Value, conversation: &Conversation, seen: u64) -> u64 {
    let found = conversation.found();
    if found.revision != seen {
        answer["links"] = json!({"revision": found.revision, "record": found.record()});
    }
    found.revision
}

pub async fn call(program: &Arc<Program>, call: Call) -> Value {
    let Ok(Set { links, web }) = Set::deserialize(call.setting) else {
        return Value::Null;
    };
    if call.stop.is_set() {
        return Value::Null; // nobody waits for it, so nothing is asked of the web
    }
    let python = Arc::new(Python {
        program: program.clone(),
        request: call.request,
        id: call.id,
    });
    let place = {
        let mut now = lock(&call.session.links.0);
        if now.0 != links.conversation {
            *now = (links.conversation, Arc::default());
        }
        now.1.clone()
    };
    let conversation = place.get_or_try_init(async || {
        let mut said = python.ask("links", json!({})).await;
        let record = Record::deserialize(said["record"].take());
        record.map(|record| Arc::new(Conversation::new(record, links.seen)))
    });
    let Ok(conversation) = conversation.await else {
        return Value::Null; // Python did not say what the conversation has, so it must answer itself
    };
    conversation
        .found()
        .told(&links.given, links.web, &links.challenges);
    if call.name == ADDRESS {
        let address = match call.args["admit"].as_str() {
            Some(address) => conversation.admit(address, &web),
            None => conversation.address(&call.args, &web),
        };
        let said = address.map(|text| Said {
            text,
            ..Said::default()
        });
        let mut said = answer(said, &[]);
        with_links(&mut said, conversation, links.seen);
        return said;
    }
    let world = python.clone();
    let answered = conversation
        .call(&program.web, &call.name, &call.args, web, world)
        .await;
    let Ok(Answered {
        said,
        engines,
        mut reads,
    }) = answered
    else {
        return Value::Null;
    };
    let mut said = answer(said, &engines);
    let seen = with_links(&mut said, conversation, links.seen);
    while reads.try_join_next().is_some() {}
    if !reads.is_empty() {
        // The model need not wait for pages that are only read ahead.
        python.tell(json!({"about": "answered", "said": said}));
        while reads.join_next().await.is_some() {}
        if let Some(said) = said.as_object_mut() {
            said.remove("links");
        }
        with_links(&mut said, conversation, seen);
    }
    said
}
