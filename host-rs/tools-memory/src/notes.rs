//! `remember`: the standing instructions a user asked to keep, in a small file (`jarvis_host/notes.py`).
//!
//! Python reads and changes the same file: for the prompt of each request, and for the page that lists
//! the notes. Whoever changes it holds its lock from the first look to the last word written.

use std::{io, path::Path};

use jarvis_program::pyjson::{dumps_letters, is_printable};
use jarvis_system::{
    scope::Stop,
    state::{State, Unread},
    until::Until,
};
use jiff::Timestamp;
use serde_json::{Map, Value, json};

use crate::{Done, Failed, Kind, Step, Told, facts, number, request::Facts, spaced, told, words};

pub const NAME: &str = "remember";
/// The argument that holds a call to the notes it takes away.
const DROPS: &str = "drops";
const VERSION: u64 = 1;

#[derive(Clone)]
struct Note {
    text: String,
    /// Left by somebody heard in PC audio.
    heard: bool,
}

pub struct Notes<'a> {
    state: State<'a>,
    stop: &'a Stop,
}

/// The text as one line of printable words, so that a note adds no lines to the list.
fn one_line(text: &str) -> String {
    let shown = |letter| if is_printable(letter) { letter } else { ' ' };
    let line = spaced(&text.chars().map(shown).collect::<String>());
    line.chars().take(facts::notes().characters).collect()
}

fn say(name: &str, with: &[(&str, &str)]) -> String {
    facts::notes().say(name, with)
}

/// What a change takes away: the note removed, and those there is no room for any more.
fn drops(mut notes: Vec<Note>, note: &str, remove: usize) -> Vec<String> {
    let mut gone = Vec::new();
    if (1..=notes.len()).contains(&remove) {
        gone.push(notes.remove(remove - 1).text);
    }
    let after = notes.len() + usize::from(!note.is_empty());
    let over = after.saturating_sub(facts::notes().kept);
    gone.extend(notes.into_iter().take(over).map(|note| note.text));
    gone
}

impl<'a> Notes<'a> {
    pub fn new(path: &'a Path, stop: &'a Stop) -> Self {
        let state = State {
            path,
            version: VERSION,
        };
        Self { state, stop }
    }

    /// `facts` is what is known of the request, which a change needs. `prepare` only reads what the
    /// prompt of every request holds.
    pub fn call(&self, step: Step, mut args: Map<String, Value>, facts: Option<Facts>) -> Done {
        let note = one_line(words(&args, "note"));
        let remove = usize::try_from(number(&args, "remove")).unwrap_or_default();
        if step == Step::Prepare {
            args.insert(DROPS.into(), drops(self.kept(), &note, remove).into());
            return Ok(args.into());
        }
        let Some(facts) = facts.filter(|facts| facts.is_own()) else {
            return Err(Failed::refused(&*facts::notes().refused));
        };
        if note.is_empty() && remove == 0 {
            return told(Told::not_done(say("nothing", &[])));
        }
        let done = self.change(&note, remove, args.get(DROPS), facts.is_heard());
        done.unwrap_or_else(|_| Err(Failed::new(say("not_saved", &[]))))
    }

    fn change(
        &self,
        note: &str,
        remove: usize,
        bound: Option<&Value>,
        heard: bool,
    ) -> io::Result<Done> {
        let lock = self.state.lock(Until::after(facts::notes().wait()))?;
        let lock = lock.ok_or(io::ErrorKind::WouldBlock)?;
        if self.stop.is_set() {
            return Ok(Err(Failed {
                kind: Kind::Stopped,
                text: String::new(),
            }));
        }
        let mut notes = self.kept();
        if bound.is_some_and(|bound| *bound != json!(drops(notes.clone(), note, remove))) {
            return Ok(told(Told::not_done(say("changed", &[]))));
        }
        if remove > notes.len() {
            let name = if notes.is_empty() {
                "no_notes"
            } else {
                "no_note"
            };
            let number = remove.to_string();
            return Ok(told(Told::not_done(say(name, &[("number", &number)]))));
        }
        let mut done = Vec::new();
        if remove > 0 {
            let gone = notes.remove(remove - 1).text;
            done.push(say("removed", &[("note", &gone)]));
        }
        if !note.is_empty() {
            done.push(say("kept", &[("note", note)]));
            if notes.iter().all(|kept| kept.text != note) {
                let text = note.to_owned();
                notes.push(Note { text, heard });
            }
        }
        self.keep(&notes)?;
        drop(lock);
        // The numbers in the instructions are from before this call.
        let listed = self.kept().into_iter().enumerate();
        let listed: Vec<_> = listed
            .map(|(at, note)| format!("{}. {}", at + 1, note.text))
            .collect();
        let listed = if listed.is_empty() {
            say("none", &[])
        } else {
            listed.join("; ")
        };
        let about = [("done", &*done.join("; ")), ("listed", &*listed)];
        Ok(told(Told::done(say("done", &about))))
    }

    /// The notes there are now: none when the file cannot be used. One of a newer Jarvis is set aside.
    fn kept(&self) -> Vec<Note> {
        let state = match self.state.read() {
            Ok(state) => state.unwrap_or_default(),
            Err(Unread::Newer) => {
                let _ = self.state.set_aside(); // one that cannot be moved stays, and a change says so
                return Vec::new();
            }
            Err(Unread::Unreadable(_)) => return Vec::new(),
        };
        let notes = state.get("notes").and_then(Value::as_array);
        let read = |entry: &Value| {
            let text = one_line(entry.get("text")?.as_str()?);
            let heard = entry.get("heard") == Some(&Value::Bool(true));
            (!text.is_empty()).then_some(Note { text, heard })
        };
        notes.into_iter().flatten().filter_map(read).collect()
    }

    /// Keeps the newest of them. Without any there is no file.
    fn keep(&self, notes: &[Note]) -> io::Result<()> {
        if notes.is_empty() {
            return self.state.remove();
        }
        let now = (Timestamp::now().as_microsecond() as f64 / 1e6).round_ties_even() as i64;
        let rows: Vec<_> = notes[notes.len().saturating_sub(facts::notes().kept)..]
            .iter()
            .map(|note| {
                let mut row = json!({"text": note.text, "at": now});
                if note.heard {
                    row["heard"] = true.into();
                }
                row
            })
            .collect();
        let state = json!({"notes": rows, "version": VERSION});
        self.state.write_text(dumps_letters(&state).as_bytes())
    }
}
