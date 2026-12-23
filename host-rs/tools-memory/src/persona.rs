//! `set_persona`: the style and the language that a user asked Jarvis to talk in for now, in a small file
//! (`jarvis_host/persona.py`).
//!
//! Python reads and changes the same file. Whoever changes it holds its lock from the first look to the
//! last word written.

use std::{io, path::Path};

use jarvis_program::pyjson::dumps;
use jarvis_settings::words::strip;
use jarvis_system::{scope::Stop, state::State, until::Until};
use serde_json::{Map, Value, json};

use crate::{Done, Failed, Told, facts, languages, request::Facts, told, words};

pub const NAME: &str = "set_persona";
const VERSION: u64 = 1;
const STYLE: &str = "style";
const LANGUAGE: &str = "language";

/// How Jarvis talks. Nothing is its own way, in English.
pub struct Kept {
    pub style: String,
    pub language: String,
    /// Somebody heard in PC audio wrote the style.
    pub heard: bool,
}

/// How Jarvis talks now. Nothing is kept of a file that cannot be read.
pub fn kept(path: &Path) -> Kept {
    let version = VERSION;
    Kept::read(&State { path, version }.look().unwrap_or_default())
}

impl Kept {
    fn read(state: &Map<String, Value>) -> Self {
        let style = strip(words(state, STYLE)).chars();
        let language = Some(words(state, LANGUAGE)).filter(|code| languages::knows(code));
        Self {
            heard: state.get("heard") == Some(&Value::Bool(true)),
            language: language.unwrap_or_default().to_owned(),
            style: style.take(facts::persona().characters).collect(),
        }
    }
}

pub struct Persona<'a> {
    state: State<'a>,
    stop: &'a Stop,
}

fn say(name: &str, with: &[(&str, &str)]) -> String {
    facts::persona().say(name, with)
}

impl<'a> Persona<'a> {
    pub fn new(path: &'a Path, stop: &'a Stop) -> Self {
        let state = State {
            path,
            version: VERSION,
        };
        Self { state, stop }
    }

    /// `facts` is what is known of the request, and `asked` the words that ask for the change. The
    /// language changes only when they name it.
    pub fn call(&self, args: &Map<String, Value>, facts: Option<Facts>, asked: &str) -> Done {
        let why = match facts {
            Some(facts) if facts.is_own() && !facts.overlap => None,
            Some(facts) => Some(match facts.instead() {
                "" if facts.overlap => "overlap",
                "" => "other",
                why => why,
            }),
            None => Some("other"),
        };
        if let Some(why) = why {
            return Err(Failed::refused(facts::persona().refused(why)));
        }
        if !args.contains_key(STYLE) && !args.contains_key(LANGUAGE) {
            return told(Told::not_done(say("nothing", &[])));
        }
        let is_heard = facts.is_some_and(Facts::is_heard);
        let done = self.change(args, is_heard, asked);
        done.unwrap_or_else(|_| Err(Failed::new(say("not_saved", &[]))))
    }

    fn change(&self, args: &Map<String, Value>, is_heard: bool, asked: &str) -> io::Result<Done> {
        let lock = self.state.lock(Until::after(facts::persona().wait()))?;
        let _lock = lock.ok_or(io::ErrorKind::WouldBlock)?;
        if self.stop.is_set() {
            return Ok(Err(Failed::stopped()));
        }
        let mut kept = Kept::read(&self.state.begin()?.unwrap_or_default());
        // What is left out stays as it is, and an empty one ends it.
        if args.contains_key(LANGUAGE) {
            let language = words(args, LANGUAGE);
            let is_new = !language.is_empty() && language != kept.language;
            if is_new && !languages::is_named(asked, language) {
                let about = [("language", languages::name(language))];
                return Ok(Err(Failed::refused(say("not_named", &about))));
            }
            language.clone_into(&mut kept.language);
        }
        if args.contains_key(STYLE) {
            strip(words(args, STYLE)).clone_into(&mut kept.style);
            // One from PC audio stays marked until the user's own replaces it.
            kept.heard = is_heard;
        }
        self.keep(&kept)?;
        Ok(told(Told::done(changed(args, &kept))))
    }

    /// Without a style and a language there is no file.
    fn keep(&self, kept: &Kept) -> io::Result<()> {
        if kept.style.is_empty() && kept.language.is_empty() {
            return self.state.remove();
        }
        let mut state = json!({STYLE: kept.style});
        if !kept.language.is_empty() {
            state[LANGUAGE] = (*kept.language).into();
        }
        if kept.heard && !kept.style.is_empty() {
            state["heard"] = true.into();
        }
        state["version"] = VERSION.into();
        self.state.write_text(dumps(&state).as_bytes())
    }
}

/// What the model is told: what changed, and nothing else.
fn changed(args: &Map<String, Value>, kept: &Kept) -> String {
    let (style, language) = (args.contains_key(STYLE), args.contains_key(LANGUAGE));
    let has_style = !kept.style.is_empty();
    let has_language = !kept.language.is_empty();
    let style_now = say(if has_style { "style" } else { "own_way" }, &[]);
    let about = [("language", languages::name(&kept.language))];
    let language_now = say(if has_language { "language" } else { "english" }, &about);
    let changes = match (style, language) {
        (true, true) => {
            let both = [("style", &*style_now), ("language", &*language_now)];
            say("both", &both)
        }
        (true, false) => style_now,
        _ => language_now,
    };
    let is_new = (style && has_style) || (language && has_language);
    say(
        if is_new { "new" } else { "back" },
        &[("changes", &changes)],
    )
}
