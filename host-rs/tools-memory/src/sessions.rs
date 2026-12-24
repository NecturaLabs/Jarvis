//! `search_transcripts`: words of earlier sessions, one of these read back, or a list of the newest
//! (`jarvis/transcript.py`, ADR 0036 and 0037).
//!
//! The call names no folder, only whose sessions are meant. What was kept may be a page's or a caller's
//! words, so it comes back as outside text.

mod first;
mod kept;
mod matching;
mod words;

use std::{collections::HashMap, path::PathBuf, time::Duration};

use jarvis_program::raw::Raw;
use jarvis_settings::{folders::Folders, words::quoted};
use jarvis_system::{names::folded, scope::Stop, until::Until};
use jarvis_tools_web::text::{cut, cut_inert, inert_chars, one_line};
use jiff::tz::TimeZone;
use serde::Deserialize;
use serde_json::{Map, Value};

use crate::{Done, Failed, Kind, Told, request::Asker, told, words as given};
use kept::{Kept, is_session, tag};
use words::{LIMITS, plain, refused, say};

/// Whose words a request is when they are the user's own, and when others were heard.
const OWN: &str = "owner_speech";
const HEARD: &str = "pc_audio";
/// The session in progress, when there is none yet.
const NONE: &str = "none";

/// One call, as the caller sends it.
#[derive(Deserialize)]
struct Asked {
    args: Map<String, Value>,
    /// Who asked (`Asker`), whose sessions are meant (`Whose`), and which one is in progress.
    #[serde(default)]
    request: Value,
    #[serde(default)]
    whose: Value,
    #[serde(default)]
    current: Value,
    /// Letters of an answer that the caller can pass on.
    room: i64,
}

/// Whose sessions are meant.
#[derive(Clone, Copy)]
enum Whose {
    /// The owner's, and those of their sandbox, each marked.
    Owner,
    /// Those of the owner's sandbox alone.
    Sandbox,
    /// Those of an account of Jarvis Web.
    Account,
}

impl Whose {
    fn read(said: &Value) -> Option<Self> {
        match said.as_str()? {
            "owner" => Some(Self::Owner),
            "sandbox" => Some(Self::Sandbox),
            "account" => Some(Self::Account),
            _ => None,
        }
    }

    /// The folders of these sessions, each with its mark. An error where an account's would be the
    /// owner's: an account's program has a state folder in which there is nothing of theirs.
    fn places(self, folders: &Folders) -> Result<Vec<(&'static str, PathBuf)>, Failed> {
        let own = folders.state.join("jarvis-host");
        let kept = |state: PathBuf| state.join("transcripts");
        Ok(match self {
            Self::Owner => vec![
                ("live", kept(own.clone())),
                ("sandbox", kept(own.join("sandbox"))),
            ],
            Self::Sandbox => vec![("", kept(own.join("sandbox")))],
            Self::Account if own.symlink_metadata().is_ok() => {
                return Err(Failed::refused(refused("not_theirs")));
            }
            Self::Account => vec![("", kept(folders.state.join("jarvis")))],
        })
    }
}

/// Does one call, and nothing when it cannot be read. Once `stop` is set it ends.
pub fn call(asked: Value, stop: &Stop) -> Option<Done> {
    let asked: Asked = serde_json::from_value(asked).ok()?;
    Some(match Folders::of_user() {
        Some(folders) => {
            let until = Until::after(Duration::from_secs(LIMITS.seconds));
            answer(&asked, &folders, stop, until)
        }
        None => Err(Failed::new(say("unread", &[]))),
    })
}

fn answer(asked: &Asked, folders: &Folders, stop: &Stop, until: Until) -> Done {
    let not_said = || Failed::refused(refused("search"));
    let asker = Asker::read(&asked.request).ok_or_else(not_said)?;
    let own = asker.own();
    own.map_err(|because| Failed::refused(refused(&format!("search{because}"))))?;
    let whose = Whose::read(&asked.whose).ok_or_else(not_said)?;
    let current = asked.current.as_str().ok_or_else(not_said)?;
    if current != NONE && !is_session(current) {
        return Err(not_said());
    }
    let search = Search {
        places: whose.places(folders)?,
        current,
        room: asked.room,
        stop,
        until,
    };
    let query = one_line(given(&asked.args, "query"));
    match given(&asked.args, "session") {
        "" if query.is_empty() => search.newest(),
        "" => search.find(&query),
        short => search.session(short, &query),
    }
}

struct Search<'a> {
    places: Vec<(&'static str, PathBuf)>,
    current: &'a str,
    room: i64,
    stop: &'a Stop,
    /// A caller that waits longer takes this program to hang, and ends every other call with it.
    until: Until,
}

/// One place that has the words: when, in which session, what it is, and the words around.
struct Hit {
    when: String,
    line: String,
}

fn unread(_: std::io::Error) -> Failed {
    Failed::new(say("unread", &[]))
}

/// What a list of sessions tells. One that ran out of time is given as far as it came.
fn listed(lines: &[String], ended: Result<(), Failed>) -> Done {
    match ended {
        Err(why) if why.kind == Kind::Stopped || lines.is_empty() => Err(why),
        _ if lines.is_empty() => told(Told::done(say("no_sessions", &[]))),
        _ => outside(say("newest_sessions", &[]) + "\n" + &lines.join("\n")),
    }
}

/// Each word of a query, without its case.
fn wanted(query: &str) -> Vec<String> {
    let words = query.split(' ').filter(|word| !word.is_empty());
    words.map(folded).collect()
}

impl Search<'_> {
    fn go_on(&self) -> Result<(), Failed> {
        if self.stop.is_set() {
            return Err(Failed {
                kind: Kind::Stopped,
                text: String::new(),
            });
        }
        if self.until.is_over() {
            return Err(Failed::new(say("too_slow", &[])));
        }
        Ok(())
    }

    fn end(&self, kept: &Kept, session: &kept::Session, most: u64) -> Result<kept::End, Failed> {
        let end = kept.end(session, most, &|| self.go_on().is_err());
        self.go_on().map(|()| end)
    }

    /// How a place is marked, when there is more than one.
    fn mark(&self, place: &str) -> String {
        if self.places.len() > 1 {
            say("where", &[("where", place)])
        } else {
            String::new()
        }
    }

    fn newest(&self) -> Done {
        let mut lines = Vec::new();
        let ended = self.list(&mut lines);
        listed(&lines, ended)
    }

    /// Adds a line for each of the newest sessions: its day, its tag and the first words the user asked
    /// in it.
    fn list(&self, lines: &mut Vec<String>) -> Result<(), Failed> {
        let mut kept = Vec::new();
        for (place, folder) in &self.places {
            kept.push((self.mark(place), Kept::open(folder).map_err(unread)?));
        }
        let sessions = kept.iter().flat_map(|(mark, kept)| {
            let newest = kept.sessions.iter().take(LIMITS.files);
            newest.map(move |session| (mark, kept, session))
        });
        let others = sessions.filter(|(.., session)| session.name != self.current);
        let mut others: Vec<_> = others.collect();
        others.sort_by(|(.., one), (.., other)| other.name.cmp(&one.name));
        let zone = TimeZone::system();
        for (mark, kept, session) in others {
            if lines.len() == LIMITS.newest.sessions {
                break;
            }
            let start = kept.start(session, LIMITS.newest.bytes, &|| self.go_on().is_err());
            self.go_on()?;
            let Some((day, words)) = first::request(&start, &zone) else {
                continue;
            };
            let with = [
                ("day", &*day),
                ("tag", session.tag()),
                ("where", mark),
                ("words", &words),
            ];
            lines.push(say("newest_line", &with));
        }
        Ok(())
    }

    fn find(&self, query: &str) -> Done {
        let mut found = Vec::new();
        for (place, folder) in &self.places {
            let kept = Kept::open(folder).map_err(unread)?;
            self.find_in(&kept, &self.mark(place), query, &mut found)?;
        }
        found.sort_by(|one, other| other.when.cmp(&one.when));
        found.truncate(LIMITS.hits);
        let about = [("query", &*quoted(query))];
        if found.is_empty() {
            return told(Told::done(say("nothing", &about)));
        }
        let head = say("found", &about);
        let lines = std::iter::once(head).chain(found.into_iter().map(|hit| hit.line));
        outside(lines.collect::<Vec<_>>().join("\n"))
    }

    fn find_in(
        &self,
        kept: &Kept,
        mark: &str,
        query: &str,
        found: &mut Vec<Hit>,
    ) -> Result<(), Failed> {
        let words = wanted(query);
        let first = query.split(' ').next().unwrap_or_default();
        let most = found.len() + LIMITS.hits;
        let mut left = LIMITS.bytes;
        for session in kept.sessions.iter().take(LIMITS.files) {
            if session.name == self.current {
                continue;
            }
            if left == 0 {
                break;
            }
            let end = self.end(kept, session, left)?;
            left = left.saturating_sub(end.size());
            for line in end.lines().rev() {
                self.go_on()?;
                let line = String::from_utf8_lossy(line);
                let Some(record) = Raw::line(&line).map(Record::read) else {
                    continue;
                };
                for (kind, text) in record.texts() {
                    let plain_case = folded(&text);
                    if !words.iter().all(|word| plain_case.contains(&**word)) {
                        continue;
                    }
                    let when = cut(plain(&record.when()), LIMITS.when);
                    let line = say(
                        "hit",
                        &[
                            ("when", &minute(&when)),
                            ("tag", session.tag()),
                            ("where", mark),
                            ("kind", &cut(plain(&kind), LIMITS.kind)),
                            ("text", &around(&text, first)),
                        ],
                    );
                    found.push(Hit { when, line });
                    if found.len() == most {
                        return Ok(());
                    }
                }
            }
        }
        Ok(())
    }

    /// The exchanges of the newest session with this tag that have the words of a query.
    fn session(&self, short: &str, query: &str) -> Done {
        let mut newest: Option<(Kept, usize, &str)> = None;
        for (place, folder) in &self.places {
            let kept = Kept::open(folder).map_err(unread)?;
            let is_meant = |name: &str| tag(name) == short && name != self.current;
            let found = kept.sessions.iter().position(|one| is_meant(&one.name));
            let Some(at) = found else { continue };
            let is_newer = newest.as_ref().is_none_or(|(known, other, _)| {
                kept.sessions[at].name > known.sessions[*other].name
            });
            if is_newer {
                newest = Some((kept, at, place));
            }
        }
        let Some((kept, at, place)) = newest else {
            return told(Told::done(say("no_session", &[("tag", short)])));
        };
        let about = [("tag", short), ("where", &*self.mark(place))];
        let end = self.end(&kept, &kept.sessions[at], LIMITS.bytes)?;
        if end.lines().next().is_none() {
            return outside(say("session_unread", &about));
        }
        let words = wanted(query);
        let mut found = self.exchanges(&end)?;
        found.retain(|exchange| {
            let said: Vec<_> = exchange.said.iter().map(|text| folded(text)).collect();
            let is_said = |word: &String| said.iter().any(|text| text.contains(&**word));
            words.iter().all(is_said)
        });
        let mut head = say("session", &about);
        if !words.is_empty() {
            head += &say("mentioning", &[("query", &quoted(query))]);
        }
        outside(self.shown(&found, &head, query))
    }

    /// As many exchanges as there is room for, the newest first.
    fn shown(&self, found: &[Exchange], head: &str, query: &str) -> String {
        if found.is_empty() {
            return say("none", &[("head", head)]);
        }
        let whole = whole(found.len(), query);
        let size = |text: &str| i64::try_from(inert_chars(text)).unwrap_or(i64::MAX);
        let length = i64::try_from(whole.chars().count()).unwrap_or(i64::MAX);
        let most = self.room.min(LIMITS.exchanges);
        let mut left = most - size(head) - LIMITS.head_room - length;
        let mut shown = Vec::new();
        let mut is_cut = false;
        for exchange in found.iter().rev() {
            let text = exchange.shown();
            let takes = size(&text) + 2;
            if takes > left {
                if shown.is_empty() {
                    // The newest alone is longer: its start, up to where the room ends.
                    let short = say("cut_short", &[]);
                    let room = usize::try_from(left - size(&short)).unwrap_or(0);
                    shown.push(cut_inert(&text, room).to_owned() + &short);
                    is_cut = true;
                }
                break;
            }
            shown.push(text);
            left -= takes;
        }
        let note = match found.len() - shown.len() {
            0 if is_cut => String::new(),
            0 => whole,
            older => say("left", &[("count", &older.to_string())]),
        };
        let head = say("newest", &[("head", head), ("note", &note)]);
        format!("{head}\n\n{}", shown.join("\n\n"))
    }

    /// The exchanges of a session in their order. A reply, a note that it was cut off and words that
    /// joined a request belong to the newest request of the same channel: a spoken and a written one
    /// may overlap.
    fn exchanges(&self, end: &kept::End) -> Result<Vec<Exchange>, Failed> {
        let mut found: Vec<Exchange> = Vec::new();
        let mut newest: HashMap<String, usize> = HashMap::new(); // by channel
        for line in end.lines() {
            self.go_on()?;
            let line = String::from_utf8_lossy(line);
            let Some(record) = Raw::line(&line).map(Record::read) else {
                continue;
            };
            let channel = record.channel.map(Raw::text).unwrap_or_default();
            let texts = record.texts().into_iter().map(|(_, text)| text);
            let texts: Vec<String> = texts.collect();
            let current = newest.get(&channel).map(|at| &mut found[*at]);
            let is_request =
                is(record.kind, "user") && record.tool_result.is_none() && record.message.is_some();
            match current {
                Some(current) if is_request && record.steering.is_some_and(Raw::is_true) => {
                    let added = match record.source() {
                        Some(who) => say("added_by", &[("who", &who)]),
                        None => say("added", &[]),
                    };
                    let about = [("added", &*added), ("text", &*texts.join(" "))];
                    current.added.push(say("joined", &about));
                    current.said.extend(texts);
                }
                _ if is_request => {
                    newest.insert(channel, found.len());
                    found.push(Exchange {
                        when: cut(record.when(), LIMITS.when),
                        label: match record.source() {
                            Some(who) => say("begun", &[("who", &who)]),
                            None => say("asked", &[]),
                        },
                        request: texts.join(" "),
                        added: Vec::new(),
                        reply: String::new(),
                        heard: None,
                        said: texts,
                    });
                }
                None => {}
                Some(current) if record.is_system("reply") => {
                    current.reply = record.content.map(Raw::text).unwrap_or_default();
                    current.said.push(current.reply.clone());
                }
                Some(current) if record.is_system("reply_cut") => {
                    current.heard = Some(record.content.map(Raw::text).unwrap_or_default());
                }
                Some(current) => current.said.extend(texts),
            }
        }
        Ok(found)
    }
}

fn outside(text: String) -> Done {
    told(Told {
        outside: true,
        ..Told::done(text)
    })
}

/// A time to the minute, as it is shown.
fn minute(when: &str) -> String {
    cut(when.into(), 16).replace('T', " ")
}

/// The words around the first place with this one, or the start of the text where only another
/// spelling of it is found.
fn around(text: &str, first: &str) -> String {
    let letters: Vec<char> = text.chars().collect();
    let at = matching::find(&letters, first).unwrap_or(0);
    let (start, end) = (
        at.saturating_sub(LIMITS.around),
        letters.len().min(at + LIMITS.around),
    );
    let dots = |is_cut| if is_cut { "..." } else { "" };
    let shown = plain(&letters[start..end].iter().collect::<String>());
    format!("{}{shown}{}", dots(start > 0), dots(end < letters.len()))
}

/// Says that all there is was shown, so that being asked for more is not taken for more to find.
fn whole(count: usize, query: &str) -> String {
    let further = say("further", &[]);
    if !query.is_empty() {
        return say("no_other", &[("further", &further)]);
    }
    let exchanges = match count {
        1 => say("one", &[]),
        _ => say("more", &[("count", &count.to_string())]),
    };
    say("whole", &[("exchanges", &exchanges), ("further", &further)])
}

/// One request of a session and what was answered.
struct Exchange {
    when: String,
    /// Who began it.
    label: String,
    request: String,
    added: Vec<String>,
    reply: String,
    /// What was heard of a reply that was cut off.
    heard: Option<String>,
    /// All texts, those of tools too, in which words are looked for.
    said: Vec<String>,
}

impl Exchange {
    /// Each part is one line, so that kept text cannot pass for another exchange. The note that a reply
    /// was cut off stands before it, where no limit takes it away.
    fn shown(&self) -> String {
        let capped = |text: &str, most: usize| {
            let text = plain(text);
            if text.chars().count() <= most {
                text
            } else {
                cut(text, most) + &say("cut", &[])
            }
        };
        let line = |name: &str, text: &str, most| say(name, &[("text", &capped(text, most))]);
        let mut lines = vec![say(
            "exchange",
            &[
                ("when", &minute(&plain(&self.when))),
                ("label", &self.label),
                ("text", &capped(&self.request, LIMITS.request)),
            ],
        )];
        let added = self.added.iter();
        lines.extend(added.map(|added| line("joined_line", added, LIMITS.added)));
        lines.extend(
            self.heard
                .iter()
                .map(|heard| line("cut_off", heard, LIMITS.heard)),
        );
        if !self.reply.is_empty() {
            lines.push(line("answered", &self.reply, LIMITS.reply));
        }
        lines.join("\n")
    }
}

/// The parts of a line that are read here.
struct Record<'a> {
    kind: Option<Raw<'a>>,
    subtype: Option<Raw<'a>>,
    content: Option<Raw<'a>>,
    message: Option<Raw<'a>>,
    tool_result: Option<Raw<'a>>,
    origin: Option<Raw<'a>>,
    timestamp: Option<Raw<'a>>,
    channel: Option<Raw<'a>>,
    steering: Option<Raw<'a>>,
    scheduled: Option<Raw<'a>>,
    noted: Option<Raw<'a>>,
    pasted: Option<Raw<'a>>,
}

fn is(value: Option<Raw<'_>>, text: &str) -> bool {
    value.is_some_and(|value| value.is(text))
}

impl<'a> Record<'a> {
    fn read(line: Raw<'a>) -> Self {
        let [
            kind,
            subtype,
            content,
            message,
            tool_result,
            origin,
            timestamp,
            channel,
            steering,
            scheduled,
            noted,
            pasted,
        ] = line.get([
            "type",
            "subtype",
            "content",
            "message",
            "toolUseResult",
            "origin",
            "timestamp",
            "channel",
            "steering",
            "scheduled",
            "noted",
            "pasted",
        ]);
        Self {
            kind,
            subtype,
            content,
            message,
            tool_result,
            origin,
            timestamp,
            channel,
            steering,
            scheduled,
            noted,
            pasted,
        }
    }

    fn is_system(&self, subtype: &str) -> bool {
        is(self.kind, "system") && is(self.subtype, subtype)
    }

    fn when(&self) -> String {
        self.timestamp.map(Raw::text).unwrap_or_default()
    }

    /// What it says, each with its kind: a request, a reply or a tool's result.
    fn texts(&self) -> Vec<(String, String)> {
        if self.is_system("reply") {
            let reply = self.content.map(Raw::text).unwrap_or_default();
            return vec![(say("reply", &[]), reply)];
        }
        let [content] = self
            .message
            .map_or([None], |message| message.get(["content"]));
        let mut texts = Vec::new();
        for block in content.map(Raw::items).unwrap_or_default() {
            let [kind, text, content] = block.get(["type", "text", "content"]);
            if is(kind, "text") && is(self.kind, "user") {
                let name = if is(self.origin, HEARD) {
                    "request_heard"
                } else {
                    "request"
                };
                texts.push((say(name, &[]), text.map(Raw::text).unwrap_or_default()));
            } else if is(kind, "tool_result") {
                let [name] = self
                    .tool_result
                    .map_or([None], |result| result.get(["name"]));
                let name = name.map_or_else(|| "tool".into(), Raw::text);
                let result = content.map(Raw::text).unwrap_or_default();
                texts.push((say("result", &[("name", &name)]), result));
            }
        }
        texts
    }

    /// Whose words a request is when not the user's alone.
    fn source(&self) -> Option<String> {
        let short = |value: Option<Raw<'_>>| {
            cut(
                plain(&value.map(Raw::text).unwrap_or_default()),
                LIMITS.kind,
            )
        };
        if self.scheduled.is_some_and(Raw::is_true) {
            return Some(say("by_job", &[]));
        }
        let note = short(self.noted);
        if !note.is_empty() {
            return Some(say("by_note", &[("note", &note)]));
        }
        if is(self.origin, HEARD) {
            return Some(say("by_heard", &[]));
        }
        if !is(self.origin, OWN) {
            return Some(say("by_other", &[("origin", &short(self.origin))]));
        }
        let pasted = self.pasted.filter(|pasted| pasted.is_whole())?;
        Some(say("by_pasted", &[("count", &pasted.text())]))
    }
}

#[cfg(test)]
mod tests;
