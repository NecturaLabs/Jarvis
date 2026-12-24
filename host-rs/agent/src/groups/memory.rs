//! What Jarvis keeps for the user (`jarvis_host/rustmemory.py`, `notes.py`, `persona.py`, `owner.py`,
//! `rustsessions.py`): long-term memory, notes, how it talks, the user's details, and what was said
//! in earlier sessions. And `forget_conversation` of `jarvis_host/app.py`.
//!
//! The toolbox judges whose request a call is, does it whole and words the answer. It is told what is
//! known of the request each time. A change that was sent is never sent again.

use std::{
    path::{Path, PathBuf},
    sync::LazyLock,
    time::Duration,
};

use jarvis_gate::Args;
use jarvis_memory::Store;
use jarvis_program::words::{fill, line};
use jarvis_services::Place;
use serde_json::{Value, json};

use crate::{
    notes::language,
    tool::{Answer, Asked, Done, Facts, Failed, Group, How, Nobody, OWN, prefix},
};

const SAVES: &str = "memory_save";
const FORGETS: &str = "memory_forget";
const SEARCHES: &str = "memory_search";
const NOTES: &str = "remember";
const STYLE: &str = "set_persona";
const DETAILS: &str = "set_owner_details";
const SESSIONS: &str = "search_transcripts";
const CLEARS: &str = "forget_conversation";
const TOOLS: [&str; 8] = [
    SAVES, FORGETS, SEARCHES, NOTES, STYLE, DETAILS, SESSIONS, CLEARS,
];
/// For a call that hangs. It waits for a busy file by itself.
const WITHIN: Duration = Duration::from_secs(15);
/// The most that a search of sessions reads takes far less.
const SESSIONS_WITHIN: Duration = Duration::from_secs(30);
/// Of a result, for what is said above a session that is read back.
const HEAD_ROOM: usize = 200;
/// Words that others may have written, kept from an earlier request.
const ORIGIN: &str = "transcript";
/// What a request was told once a search found that nothing is kept.
const EMPTY: &str = "empty-memory";

static WORDS: LazyLock<Value> = LazyLock::new(|| {
    let words = include_str!("../../../../contracts/memory_tools.json");
    serde_json::from_str(words).expect("the words of memory are JSON")
});
static SESSION_WORDS: LazyLock<Value> = LazyLock::new(|| {
    let words = include_str!("../../../../contracts/session_search.json");
    let words: Value = serde_json::from_str(words).expect("the words of sessions are JSON");
    words["said"].clone()
});

fn word(words: &'static Value) -> &'static str {
    words.as_str().unwrap_or_default()
}

/// What is said when a call that changed nothing gave no answer.
fn missing(tool: &str) -> &'static str {
    word(match tool {
        NOTES => &WORDS["notes"]["said"]["not_saved"],
        STYLE => &WORDS["persona"]["said"]["not_saved"],
        SESSIONS => &SESSION_WORDS["unread"],
        _ => &WORDS["said"]["not_read"],
    })
}

/// What is said of a request that ended before its call did anything.
fn ended(tool: &str) -> &'static str {
    let ended = &WORDS["ended"];
    word(match tool {
        NOTES => &ended["notes"],
        STYLE => &ended["style"],
        DETAILS => &ended["details"],
        SESSIONS => &SESSION_WORDS["ended"],
        _ => &ended["memory"],
    })
}

/// What was done, and nothing where nobody knows.
fn done(tool: &str, answer: Answer) -> Result<Option<Value>, Failed> {
    let mut said = match answer {
        Answer::Said(said) => said,
        Answer::NotTaken => return Err(Failed::new(How::Failed, missing(tool))),
        Answer::Unknown => return Ok(None),
    };
    let failed = &said["failed"];
    if failed.is_object() {
        let why = failed["text"].as_str().unwrap_or_default();
        return Err(match failed["kind"].as_str() {
            Some("stopped") => Failed::new(How::Stopped, ended(tool)),
            Some("refused") => Failed::new(How::Refused, why),
            _ => Failed::new(How::Failed, why),
        });
    }
    Ok(Some(said["done"].take()).filter(Value::is_object))
}

pub struct Memories {
    /// Where all of it lies but the user's details, which are settings.
    state: PathBuf,
    settings: String,
    /// Whose memories and whose sessions they are, as the toolbox is told.
    whose: &'static str,
    sessions: &'static str,
    session: String,
}

/// An account of Jarvis Web.
const ACCOUNT: &str = "account";

impl Memories {
    /// Those of an account of Jarvis Web. A search of its chats leaves out this one.
    pub fn of_web(place: &Place, session: &str) -> Self {
        Self {
            whose: ACCOUNT,
            sessions: ACCOUNT,
            ..Self::new(place, session)
        }
    }

    fn person(&self) -> &'static str {
        if self.whose == ACCOUNT {
            "user"
        } else {
            "owner"
        }
    }

    pub fn new(place: &Place, session: &str) -> Self {
        Self {
            state: PathBuf::from(&place.state),
            settings: place.settings_file(),
            whose: "owner",
            sessions: if place.sandbox { "sandbox" } else { "owner" },
            session: session.into(),
        }
    }

    fn file(&self, tool: &str) -> PathBuf {
        match tool {
            NOTES => self.state.join("notes.json"),
            STYLE => self.style(),
            DETAILS => Path::new(&self.settings).into(),
            _ => self.state.join("memory.sqlite"),
        }
    }

    fn style(&self) -> PathBuf {
        self.state.join("persona.json")
    }

    /// Has the toolbox do one step of a call.
    fn ask(&self, asked: &Asked<'_>, step: &str) -> Result<Option<Value>, Failed> {
        let (tool, moment) = (&*asked.tool.name, asked.moment);
        let request = &moment.request;
        let mut args = json!({
            "args": asked.args,
            "step": step,
            "request": {
                "owner_asked": moment.is_the_users(),
                "heard": request.foreign,
                "scheduled": request.scheduled,
                "outside": !request.outside.is_empty(),
                "overlap": request.overlap,
                "told_empty": moment.once.knows(EMPTY),
            },
            "whose": self.whose,
        });
        let names_language = asked.args.get("language").is_some_and(|it| it != "");
        if tool == STYLE && names_language {
            // They are asked for a language alone, and given for nothing else.
            args["words"] = moment.asking_words().into();
        }
        let setting = json!({
            "file": self.file(tool),
            "language": language(&self.style()),
        });
        let answer = asked
            .desk
            .ask(tool, args, setting, WITHIN, "memory", Nobody);
        done(tool, answer)
    }

    /// What follows on a memory that may be gone: the copy that it is still in, if there is one.
    fn left(&self) -> String {
        let file = self.file(SAVES);
        let left = Store::new(&file).drop_backup();
        let said = |left: String| fill(word(&WORDS["said"]["left"]), &[("left", &left)]);
        left.err().map(said).unwrap_or_default()
    }

    /// What is told of a change that nobody saw the end of.
    fn unknown(&self, tool: &str, args: &Args) -> Done {
        let id = args.get("id").map(Value::to_string).unwrap_or_default();
        let (name, takes_away) = match tool {
            NOTES => ("notes", false),
            STYLE => ("style", false),
            DETAILS => ("details", false),
            FORGETS => ("forgotten", true),
            _ => ("kept", args.get("replaces").is_some_and(|id| *id != 0)),
        };
        let left = if takes_away {
            self.left()
        } else {
            String::new()
        };
        let with = [("left", &*left), ("id", &*id), ("person", self.person())];
        let reason = fill(word(&WORDS["unknown"][name]), &with);
        let text = line(prefix(3), &reason, word(&WORDS["unknown"]["step"]));
        Done {
            is_uncertain: true,
            ..Done::not(text, "")
        }
    }

    fn change(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let Some(done) = self.ask(asked, "run")? else {
            return if asked.tool.side_effect {
                Ok(self.unknown(&asked.tool.name, asked.args))
            } else {
                Err(Failed::new(How::Failed, missing(&asked.tool.name)))
            };
        };
        match done["empty"].as_bool() {
            Some(true) => {
                asked.moment.once.was_told(EMPTY);
            }
            Some(false) => asked.moment.once.forget(EMPTY),
            None => {}
        }
        Ok(Done {
            is_ok: done["ok"] == true,
            note: done["note"].as_str().unwrap_or_default().into(),
            ..told(&done)
        })
    }

    /// Looks through the earlier sessions of the profile in use.
    fn search(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let request = &asked.moment.request;
        let session = Some(&*self.session).filter(|session| !session.is_empty());
        let args = json!({
            "args": asked.args,
            "request": {
                "owner_asked": asked.moment.is_the_users(),
                "heard": request.foreign,
                "scheduled": request.scheduled,
            },
            "whose": self.sessions,
            "current": session.unwrap_or("none"),
            "room": asked.desk.limits.tool_text_chars.saturating_sub(HEAD_ROOM),
        });
        let within = SESSIONS_WITHIN;
        let answer = asked
            .desk
            .ask(SESSIONS, args, Value::Null, within, "sessions", Nobody);
        let done = done(SESSIONS, answer)?;
        let done = done.ok_or_else(|| Failed::new(How::Failed, missing(SESSIONS)))?;
        Ok(told(&done))
    }
}

/// The conversation is cleared by whoever has it, once the request is over.
fn clear(asked: &Asked<'_>) -> Result<Done, Failed> {
    let (moment, said) = (asked.moment, &WORDS["conversation"]);
    let may_ask = moment.is_the_users() || moment.request.delegated;
    if !may_ask || moment.request.scheduled {
        return Err(Failed::new(How::Failed, word(&said["refused"])));
    }
    Ok(Done {
        forgets: true,
        ..Done::of(word(&said["forgotten"]))
    })
}

fn told(done: &Value) -> Done {
    Done {
        origin: if done["outside"] == true { ORIGIN } else { OWN }.into(),
        ..Done::of(done["text"].as_str().unwrap_or_default())
    }
}

impl Group for Memories {
    fn has(&self, tool: &str) -> bool {
        TOOLS.contains(&tool)
    }

    /// What is kept goes into later requests, and text from outside could have written it.
    fn facts(&self, asked: &Asked<'_>) -> Result<Facts, Failed> {
        let stays = [SAVES, FORGETS, NOTES, DETAILS].contains(&&*asked.tool.name);
        let is_serious = stays && !asked.moment.request.outside.is_empty();
        let why = is_serious.then(|| word(&WORDS["serious"]));
        Ok(Facts {
            serious: why.unwrap_or_default().into(),
            ..Facts::default()
        })
    }

    /// Binds a change to the words that it takes away.
    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        if !asked.tool.prepares {
            return Ok(asked.args.clone());
        }
        match self.ask(asked, "prepare")? {
            Some(Value::Object(args)) => Ok(args),
            _ => Err(Failed::new(How::Failed, missing(&asked.tool.name))),
        }
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        match &*asked.tool.name {
            CLEARS => clear(asked),
            SESSIONS => self.search(asked),
            _ => self.change(asked),
        }
    }

    fn looks_for(&self, tool: &str, args: &Args) -> Option<String> {
        let given = |name: &str| args.get(name).and_then(Value::as_str).unwrap_or_default();
        let is_search = tool == SESSIONS && given("session").is_empty();
        is_search.then(|| given("query").into())
    }
}

#[cfg(test)]
mod tests {
    use std::fs;

    use jarvis_memory::backup;

    use super::*;

    #[test]
    fn a_change_that_nobody_saw_the_end_of_is_told_with_what_it_may_have_left() {
        let folder = tempfile::tempdir().unwrap();
        let memories = Memories {
            state: folder.path().into(),
            settings: String::new(),
            whose: "owner",
            sessions: "owner",
            session: String::new(),
        };
        let told = |tool: &str, args: Value| {
            let done = memories.unknown(tool, args.as_object().unwrap());
            assert!(done.is_uncertain && !done.is_ok, "{}", done.text);
            let ends = "Don't try it again in this request. Tell the owner you don't know.";
            assert!(done.text.ends_with(ends), "{}", done.text);
            assert!(!done.text.contains(['{', '}']), "{}", done.text);
            done.text
        };
        let new = json!({"text": "a"});
        let corrects = json!({"text": "a", "replaces": 2});
        for (tool, args, says) in [
            (SAVES, &new, "it may or may not have been kept"),
            (SAVES, &corrects, "it may or may not have been kept"),
            (FORGETS, &json!({"id": 7}), "memory [7] may or may not"),
            (NOTES, &new, "the notes may or may not"),
            (STYLE, &new, "the way you talk may or may not"),
            (DETAILS, &new, "the owner's details may or may not"),
        ] {
            let text = told(tool, args.clone());
            assert!(text.starts_with(&format!("Uncertain: {says}")), "{text}");
        }

        // A folder in the place of the copy of the memories is never deleted.
        let copy = backup(&folder.path().join("memory.sqlite"));
        fs::create_dir_all(copy.join("a")).unwrap();
        let copy = copy.file_name().unwrap().to_str().unwrap();
        assert!(told(FORGETS, json!({"id": 7})).contains(copy));
        assert!(told(SAVES, corrects).contains(copy));
        assert!(!told(SAVES, new).contains(copy));
    }
}
