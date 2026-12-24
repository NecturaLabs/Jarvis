//! What is kept of each request in its chat's transcript, as it happens (ADR 0036): the request,
//! each answer of the model, each result of a tool, and the reply. The part of
//! `jarvis/transcript.py` that writes.
//!
//! A transcript is a file of JSON lines, each naming the one before it. The Python server writes in
//! the same files. One that was quiet for long is compressed, and restored before it is written to.

use std::{
    fs::{File, TryLockError},
    io::{self, Read as _, Write as _},
    os::unix::fs::FileExt as _,
    path::Path,
    sync::{Mutex, PoisonError},
    thread,
    time::{Duration, Instant, SystemTime},
};

use anyhow::{Context as _, bail, ensure};
use jarvis_contracts::{LIMITS, TEXTS};
use jarvis_secrets::{masked, masked_value, typed::TYPED};
use jarvis_system::inside::Inside;
use jarvis_tools_web::service::json as read_json;
use jiff::Timestamp;
use rustix::fs::{AtFlags, FileType, Mode, OFlags, Stat, fstat};
use ruzstd::{
    decoding::StreamingDecoder,
    encoding::{CompressionLevel, compress_to_vec},
};
use serde_json::{Map, Value, json};

use crate::{
    COLD, TRANSCRIPT, TRANSCRIPTS,
    bytes::{hex, random, sha256, token},
    is_session, typed,
};

type Object = Map<String, Value>;

/// Letters of one text. A longer one is cut and says so.
const LONGEST: usize = 1_000_000;
pub const CUT: &str = TEXTS.at("transcript").at("cut").words();
/// In place of a call's arguments that cannot be read: nobody can tell a password among them.
const UNREAD: &str = TEXTS.at("transcript").at("unread").words();
/// In place of what was heard in PC audio, which is a stranger's speech.
const HEARD: &str = TEXTS.at("transcript").at("heard").words();
/// How many lists and objects of a call's arguments may lie in one another. With more, a line could not
/// be read again.
const DEEPEST: usize = LIMITS.at("call_arguments").at("nested").whole();
/// Bytes of a compressed transcript, and of what comes out of it. One with more is not ours.
const MOST_RESTORED: u64 = 256 * 1024 * 1024;
/// How much is read at once, back from the end, to find the last line.
const PART: u64 = 64 * 1024;
/// Bytes of the longest line that is ours. The tools' program can put any other in the folder.
const LONGEST_LINE: u64 = 64 * 1024 * 1024;
const PATIENCE: Duration = Duration::from_secs(2);
/// The transcripts below Jarvis's own folder.
const ON_PC: &str = "transcripts";
pub const PICTURES: &str = "pictures";
const PRIVATE: Mode = Mode::RUSR.union(Mode::WUSR);
/// Whose words a request is: in this chat always the user's own.
pub const OWN: &str = "owner_speech";
/// What writes the lines of Jarvis Web.
const WEB: &str = "web";
/// Letters of a thought or of a call's arguments that were written after PC audio was heard.
const UNHEARD: &str = TEXTS.at("transcript").at("after_heard").words();

/// A picture sent with a request.
pub struct Picture {
    pub name: String,
    pub mime: String,
    pub data: Vec<u8>,
}

pub struct Transcript {
    folder: Inside,
    session: String,
    /// What writes: a front, by its name.
    channel: String,
    /// An answer that types into a page, and the line for it. It is written before what comes next,
    /// once it is known whether that is a password.
    waiting: Mutex<Option<(Value, Value)>>,
    /// How long another writer may hold the file.
    patience: Duration,
}

/// The folder with the transcripts of a profile, made when it is missing. No part of it is a link.
pub fn folder(profile: &Path) -> io::Result<Inside> {
    let names = TRANSCRIPTS.split('/');
    names.fold(Inside::root(profile), |folder, name| folder?.folder(name))
}

impl Transcript {
    /// The one of a chat of Jarvis Web.
    pub fn of(profile: &Path, session: &str) -> anyhow::Result<Self> {
        Self::within(folder(profile)?, session, WEB)
    }

    /// The one of a session on the user's own PC. `state` is Jarvis's folder there.
    pub fn on_pc(state: &Path, session: &str, channel: &str) -> anyhow::Result<Self> {
        let folder = Inside::root(state)?.folder(ON_PC)?;
        Self::within(folder, session, channel)
    }

    fn within(folder: Inside, session: &str, channel: &str) -> anyhow::Result<Self> {
        ensure!(is_session(session), "no name of a transcript");
        Ok(Self {
            folder,
            session: session.to_owned(),
            channel: channel.to_owned(),
            waiting: Mutex::default(),
            patience: PATIENCE,
        })
    }

    /// Keeps the words of a request with its pictures.
    pub fn request(&self, words: &str, pictures: &[Picture]) -> anyhow::Result<()> {
        self.request_of(words, words, OWN, false, pictures)
    }

    /// The same of a request that may be somebody else's: only the `own` of its words are the user's.
    pub fn request_of(
        &self,
        words: &str,
        own: &str,
        origin: &str,
        is_scheduled: bool,
        pictures: &[Picture],
    ) -> anyhow::Result<()> {
        let text = json!({"type": "text", "text": cut(words)});
        let pictures = pictures.iter().map(|it| self.picture(it));
        let content: Vec<_> = std::iter::once(text).chain(pictures).collect();
        let mut record = json!({
            "type": "user",
            "origin": origin,
            // By these a chat is named in the list of earlier ones.
            "words": cut(own),
            "message": {"role": "user", "content": content},
        });
        if is_scheduled {
            record["scheduled"] = true.into();
        }
        self.write(record)
    }

    /// Notes that the conversation was forgotten. A transcript that is gone stays gone.
    pub fn cleared(&self) -> anyhow::Result<()> {
        let ends = [TRANSCRIPT, COLD].map(|end| format!("{}.{end}", self.session));
        if !ends.iter().any(|name| self.folder.has(name)) {
            return Ok(());
        }
        self.write(json!({"type": "system", "subtype": "cleared"}))
    }

    /// Names a recording that is kept beside the transcript, a spoken `request` or `reply`, by its path
    /// below the state folder.
    pub fn speech(&self, kind: &str, file: &str) -> anyhow::Result<()> {
        self.write(json!({"type": "system", "subtype": "speech", "kind": kind, "file": file}))
    }

    /// Keeps words that the user added while the request ran.
    pub fn added(&self, words: &str) -> anyhow::Result<()> {
        self.added_by(words, OWN)
    }

    /// The same of words that may be somebody else's.
    pub fn added_by(&self, words: &str, origin: &str) -> anyhow::Result<()> {
        self.write(json!({
            "type": "user",
            "origin": origin,
            "words": "",
            "message": {"role": "user", "content": [{"type": "text", "text": cut(words)}]},
            "steering": true,
        }))
    }

    /// Keeps an answer of the model whole: what it thought, its words and the tools it called.
    pub fn answer(&self, answer: &Value, step: u64, took: Duration) -> anyhow::Result<()> {
        self.answer_in("normal", answer, step, took, false)
    }

    /// The same of an answer in a mode. After PC audio `is_heard` only the length is kept of what may
    /// repeat it.
    pub fn answer_in(
        &self,
        mode: &str,
        answer: &Value,
        step: u64,
        took: Duration,
        is_heard: bool,
    ) -> anyhow::Result<()> {
        let why = answer["finish_reason"].as_str().unwrap_or_default();
        let line = json!({
            "type": "assistant",
            "mode": mode,
            "step": step,
            "seconds": seconds(took),
            "message": {
                "role": "assistant",
                "content": blocks(answer, is_heard),
                "stop_reason": why,
                "usage": {
                    "input_tokens": answer["usage"]["prompt_tokens"],
                    "output_tokens": answer["usage"]["completion_tokens"],
                    "cache_read_input_tokens": answer["timings"]["cache_n"],
                },
            },
        });
        if typed::has_typed(answer) && !is_heard {
            return self.file_waiting(Some((line, answer.clone())));
        }
        self.write(line)
    }

    /// Keeps what a tool gave back, and from where that came.
    pub fn result(&self, key: &str, result: &Shown<'_>) -> anyhow::Result<()> {
        let Shown {
            name,
            text,
            ok,
            origin,
        } = *result;
        let heard = (origin == "pc_audio")
            .then(|| HEARD.replace("{length}", &text.chars().count().to_string()));
        let text = heard.as_deref().unwrap_or(text);
        self.write(json!({
            "type": "user",
            "toolUseResult": {"name": name, "ok": ok, "origin": origin},
            "message": {
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": key,
                    "content": cut(text),
                    "is_error": !ok,
                }],
            },
        }))
    }

    /// Keeps what the user was given.
    pub fn reply(&self, text: &str, took: Duration) -> anyhow::Result<()> {
        self.reply_of(text, took, false)
    }

    /// The same of a request that the user may have stopped.
    pub fn reply_of(&self, text: &str, took: Duration, is_stopped: bool) -> anyhow::Result<()> {
        let mut line = json!({
            "type": "system",
            "subtype": "reply",
            "content": cut(text),
            "seconds": seconds(took),
        });
        if is_stopped {
            line["stopped"] = true.into();
        }
        self.write(line)
    }

    /// Notes what was heard of a reply that was cut off.
    pub fn heard(&self, text: &str) -> anyhow::Result<()> {
        self.write(json!({"type": "system", "subtype": "reply_cut", "content": cut(text)}))
    }

    /// Keeps a picture, and says where. One that cannot be kept is named all the same.
    fn picture(&self, picture: &Picture) -> Value {
        let ending = match picture.mime.as_str() {
            "image/png" => ".png",
            "image/jpeg" => ".jpg",
            "image/webp" => ".webp",
            "image/gif" => ".gif",
            _ => ".bin",
        };
        // By what it shows, so that the same one is kept once.
        let name = format!("{}{ending}", hex(&sha256(&picture.data)));
        let _ = self.keep(&name, &picture.data);
        json!({
            "type": "image",
            "name": picture.name,
            "source": {
                "type": "file",
                "media_type": picture.mime,
                "path": format!("{PICTURES}/{name}"),
            },
        })
    }

    fn keep(&self, name: &str, mut data: &[u8]) -> anyhow::Result<()> {
        let folder = self.folder.folder(PICTURES)?;
        if folder.has_file(name) {
            // As new as the chat that names it now.
            let file = folder.file(name, OFlags::RDONLY)?;
            file.set_modified(SystemTime::now())?;
        } else {
            put(&folder, name, &mut data, MOST_RESTORED)?;
        }
        Ok(())
    }

    fn write(&self, record: Value) -> anyhow::Result<()> {
        let before = self.file_waiting(None);
        self.file(&record).and(before)
    }

    /// Writes the answer that waits, and has the one after it wait.
    fn file_waiting(&self, next: Option<(Value, Value)>) -> anyhow::Result<()> {
        let mut waiting = self.waiting.lock().unwrap_or_else(PoisonError::into_inner);
        let before = std::mem::replace(&mut *waiting, next);
        drop(waiting);
        let Some((mut line, answer)) = before else {
            return Ok(());
        };
        line["message"]["content"] = blocks(&answer, false).into();
        self.file(&line)
    }

    fn file(&self, record: &Value) -> anyhow::Result<()> {
        let Value::Object(record) = masked_value(record, &|text| masked(text)) else {
            bail!("a line that is no object");
        };
        let session = &self.session;
        let access = OFlags::RDWR | OFlags::CREATE;
        // The first lock is for the moment a file takes the place of another, the second as ever.
        let _lock = self.lock()?;
        self.restore(MOST_RESTORED)?;
        let name = format!("{session}.{TRANSCRIPT}");
        let access = access | OFlags::APPEND;
        let mut file = self.folder.file_with(&name, access, PRIVATE)?;
        let kind = FileType::from_raw_mode(fstat(&file)?.st_mode);
        ensure!(kind == FileType::RegularFile, "no transcript at its name");
        hold(&file, self.patience)?;
        let last = last_line(&file, LONGEST_LINE)?;
        let mut line = Object::new();
        line.insert("parentUuid".into(), last.uuid.into());
        line.extend(record);
        line.insert("uuid".into(), uuid()?.into());
        line.insert("timestamp".into(), now().into());
        line.insert("sessionId".into(), session.as_str().into());
        line.insert("channel".into(), self.channel.as_str().into());
        // A line that a crash cut short is ended first, so that it does not swallow this one.
        let mut whole = if last.is_ended {
            Vec::new()
        } else {
            vec![b'\n']
        };
        serde_json::to_writer(&mut whole, &line)?;
        whole.push(b'\n');
        Ok(file.write_all(&whole)?)
    }

    /// Puts a compressed transcript back, ready for the next request of its chat.
    pub fn thaw(&self) -> anyhow::Result<()> {
        let _lock = self.lock()?;
        self.restore(MOST_RESTORED)
    }

    /// Compresses the transcript when nobody changed it since `quiet`. Whether it did: it is as it was
    /// after an error, and when somebody writes to it meanwhile.
    pub fn freeze(&self, quiet: SystemTime) -> anyhow::Result<bool> {
        let name = format!("{}.{TRANSCRIPT}", self.session);
        let cold = format!("{}.{COLD}", self.session);
        let mut file = self.folder.file(&name, OFlags::RDONLY)?;
        let (before, about) = (fstat(&file)?, file.metadata()?);
        if !about.is_file() || about.modified()? > quiet || about.len() > MOST_RESTORED {
            return Ok(false);
        }
        let mut whole = Vec::new();
        file.read_to_end(&mut whole)?;
        let packed = compress_to_vec(&whole[..], CompressionLevel::Fastest);
        // The original goes, so what takes its place has to be the same.
        let read =
            StreamingDecoder::new(&packed[..]).map_err(|error| anyhow::anyhow!("{error}"))?;
        let mut again = Vec::with_capacity(whole.len());
        read.take(whole.len() as u64 + 1).read_to_end(&mut again)?;
        ensure!(again == whole, "it would not come back as it was");
        // That took a while. Whoever writes goes first, and the next time is soon enough for this.
        let _lock = self.lock()?;
        let now = self.folder.info(name.as_str())?;
        let is_same = |one: &Stat, other: &Stat| {
            (one.st_dev, one.st_ino, one.st_size) == (other.st_dev, other.st_ino, other.st_size)
                && (one.st_mtime, one.st_mtime_nsec) == (other.st_mtime, other.st_mtime_nsec)
        };
        if !is_same(&before, &now) {
            return Ok(false);
        }
        put(&self.folder, &cold, &mut &packed[..], MOST_RESTORED)?;
        self.folder.remove(&*name)?;
        Ok(true)
    }

    /// For the moment a file takes the place of another.
    fn lock(&self) -> anyhow::Result<File> {
        let lock = format!(".{}.lock", self.session);
        let lock = (self.folder).file_with(&lock, OFlags::RDWR | OFlags::CREATE, PRIVATE)?;
        hold(&lock, self.patience)?;
        Ok(lock)
    }

    /// Puts a compressed transcript back as it was.
    fn restore(&self, most: u64) -> anyhow::Result<()> {
        let name = format!("{}.{TRANSCRIPT}", self.session);
        let cold = format!("{}.{COLD}", self.session);
        if self.folder.has(&name) || !self.folder.has_file(&cold) {
            return Ok(());
        }
        let packed = self.folder.file(&cold, OFlags::RDONLY)?;
        ensure!(packed.metadata()?.len() <= most, "too long");
        let whole = StreamingDecoder::new(packed).map_err(|error| anyhow::anyhow!("{error}"))?;
        let mut whole = whole.take(most + 1);
        let new = put(&self.folder, &name, &mut whole, most)?;
        ensure!(new <= most, "too long");
        self.folder.remove(&cold)?;
        Ok(())
    }
}

/// A tool's result, and what kind of text it is.
pub struct Shown<'a> {
    pub name: &'a str,
    pub text: &'a str,
    pub ok: bool,
    pub origin: &'a str,
}

/// Writes a file whole before it gets its name. Says how long it is; one that is longer than `most`
/// gets no name.
fn put(folder: &Inside, name: &str, from: &mut impl io::Read, most: u64) -> anyhow::Result<u64> {
    let new = format!(".{}.new", token()?);
    let access = OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL;
    let mut file = folder.file_with(&new, access, PRIVATE)?;
    let done = io::copy(from, &mut file).and_then(|size| {
        if size <= most {
            file.sync_all()?;
            folder.rename(&new, name)?;
        }
        Ok(size)
    });
    if !done.as_ref().is_ok_and(|size| *size <= most) {
        folder.remove_with(new.as_str(), AtFlags::empty())?;
    }
    Ok(done?)
}

fn hold(file: &File, patience: Duration) -> anyhow::Result<()> {
    let until = Instant::now() + patience;
    loop {
        match file.try_lock() {
            Ok(()) => return Ok(()),
            Err(TryLockError::WouldBlock) if Instant::now() < until => {
                thread::sleep(Duration::from_millis(10));
            }
            Err(error) => return Err(error).context("the transcript is in use"),
        }
    }
}

struct Last {
    uuid: Option<String>,
    is_ended: bool,
}

/// The name of the last line, if that is no longer than `longest`, and whether the line has its end.
fn last_line(file: &File, longest: u64) -> io::Result<Last> {
    let size = file.metadata()?.len();
    let mut end = *b"\n";
    if let Some(at) = size.checked_sub(1) {
        file.read_exact_at(&mut end, at)?;
    }
    let is_ended = end == *b"\n";
    let mut at = if is_ended {
        size.saturating_sub(1)
    } else {
        size
    };
    let least = at.saturating_sub(longest);
    let mut parts = Vec::new(); // the last one first
    while at > 0 {
        if at <= least {
            return Ok(Last {
                uuid: None,
                is_ended,
            });
        }
        let start = at.saturating_sub(PART);
        let mut part = vec![0; usize::try_from(at - start).unwrap_or_default()];
        file.read_exact_at(&mut part, start)?;
        let begins = part.iter().rposition(|byte| *byte == b'\n');
        part.drain(..begins.map_or(0, |at| at + 1));
        parts.push(part);
        at = if begins.is_some() { 0 } else { start };
    }
    parts.reverse();
    let read = serde_json::from_slice::<Value>(&parts.concat()).ok();
    let uuid = read.and_then(|line| line["uuid"].as_str().map(str::to_owned));
    Ok(Last { uuid, is_ended })
}

fn blocks(answer: &Value, is_heard: bool) -> Vec<Value> {
    let length = |text: &str| UNHEARD.replace("{length}", &text.chars().count().to_string());
    let said = |name: &str| answer[name].as_str().filter(|text| !text.is_empty());
    let thought = said("reasoning_content")
        .map(|thought| {
            if is_heard {
                length(thought)
            } else {
                cut(thought)
            }
        })
        .map(|thought| json!({"type": "thinking", "thinking": thought}));
    let text = said("content").map(|text| json!({"type": "text", "text": cut(text)}));
    let calls = answer["tool_calls"].as_array().into_iter().flatten();
    let calls = calls.filter(|call| call.is_object()).map(|call| {
        let function = &call["function"];
        let word = |value: &Value| value.as_str().unwrap_or_default().to_owned();
        json!({
            "type": "tool_use",
            "id": word(&call["id"]),
            "name": word(&function["name"]),
            "input": if is_heard {
                length(function["arguments"].as_str().unwrap_or_default()).into()
            } else {
                input(typed::arguments(function))
            },
        })
    });
    thought.into_iter().chain(text).chain(calls).collect()
}

/// The arguments of a call as the object the model wrote. Text that is none is not kept: a password in it
/// has no name by which it would be masked.
fn input(given: Value) -> Value {
    let Value::String(text) = given else {
        return given;
    };
    if text.is_empty() || text == TYPED {
        return text.into();
    }
    let read = read_json(text.as_bytes()).filter(|read| is_flat(read, DEEPEST));
    read.unwrap_or_else(|| {
        let length = text.chars().count().to_string();
        UNREAD.replace("{length}", &length).into()
    })
}

/// Whether nothing in it is deeper than this.
pub fn is_flat(value: &Value, depth: usize) -> bool {
    let inner: Vec<&Value> = match value {
        Value::Array(inner) => inner.iter().collect(),
        Value::Object(inner) => inner.values().collect(),
        _ => return true,
    };
    depth > 0 && inner.into_iter().all(|inner| is_flat(inner, depth - 1))
}

/// Shortens a text that is longer than one is kept, so that it is still seen to be cut.
pub fn shorten(text: &mut String) {
    if let Some((end, _)) = text.char_indices().nth(LONGEST + 1) {
        text.truncate(end);
    }
}

pub fn cut(text: &str) -> String {
    text.char_indices().nth(LONGEST).map_or_else(
        || text.to_owned(),
        |(end, _)| format!("{} {CUT}", &text[..end]),
    )
}

/// To the thousandth, as Python rounds.
fn seconds(took: Duration) -> f64 {
    let rounded = format!("{:.3}", took.as_secs_f64());
    rounded.parse().unwrap_or_default()
}

fn now() -> String {
    format!("{:.3}", Timestamp::now())
}

/// A name for a line that no other has: UUID version 4.
fn uuid() -> anyhow::Result<String> {
    let mut bytes = random::<16>()?;
    bytes[6] = bytes[6] & 0x0f | 0x40;
    bytes[8] = bytes[8] & 0x3f | 0x80;
    let all = hex(&bytes);
    let parts = [0..8, 8..12, 12..16, 16..20, 20..32];
    Ok(parts.map(|part| &all[part]).join("-"))
}

#[cfg(test)]
mod tests {
    use std::{
        fs,
        os::unix::fs::{PermissionsExt as _, symlink},
        sync::atomic::{AtomicBool, Ordering},
    };

    use jarvis_secrets::typed::typed;
    use jarvis_system::folder::Private;
    use rustix::{
        fs::{CWD, mknodat},
        process::umask,
    };
    use serde::Deserialize;

    use super::*;
    use crate::bytes::unhex;

    const CASES: &str = include_str!("../../../contracts/cases/web_engine.json");
    const SESSION: &str = "20260102-030405-0a1b2c";
    /// A hundred lines with the word `herons`, compressed.
    const COLD_WORDS: &[u8] = b"\x28\xb5\x2f\xfd\x60\xbc\x01\x75\x00\x00\x38\x68\x65\x72\x6f\x6e\x73\x0a\x01\x00\xb2\x54\x15\x23";

    #[derive(Deserialize)]
    struct Case {
        before: String,
        cold: String,
        writes: Vec<(String, Value)>,
        after: String,
    }

    struct Place {
        profile: Private,
    }

    impl Place {
        fn new() -> io::Result<Self> {
            let profile = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
            fs::create_dir_all(profile.path().join(TRANSCRIPTS))?;
            Ok(Self { profile })
        }

        fn file(&self, ending: &str) -> std::path::PathBuf {
            let folder = self.profile.path().join(TRANSCRIPTS);
            folder.join(format!("{SESSION}.{ending}"))
        }

        fn transcript(&self) -> anyhow::Result<Transcript> {
            Transcript::of(self.profile.path(), SESSION)
        }
    }

    fn write(to: &Transcript, how: &str, what: &Value) -> anyhow::Result<()> {
        let word = |name: &str| what[name].as_str().unwrap_or_default();
        let took = Duration::from_secs_f64(what["seconds"].as_f64().unwrap_or_default());
        match how {
            "request" => {
                let pictures = what["pictures"].as_array().into_iter().flatten();
                let pictures = pictures.map(|it| {
                    let word = |name: &str| it[name].as_str().unwrap_or_default().to_owned();
                    let data = unhex(&word("data"))?;
                    Ok(Picture {
                        name: word("name"),
                        mime: word("mime"),
                        data,
                    })
                });
                let pictures = pictures.collect::<anyhow::Result<Vec<_>>>()?;
                to.request(word("words"), &pictures)
            }
            "added" => to.added(word("words")),
            "answer" => to.answer(&what["answer"], what["step"].as_u64().unwrap_or(1), took),
            "result" => {
                let shown = Shown {
                    name: word("name"),
                    text: word("text"),
                    ok: what["ok"].as_bool().unwrap_or_default(),
                    origin: word("origin"),
                };
                to.result(word("key"), &shown)
            }
            "reply" => to.reply(word("text"), took),
            "typed" => {
                let call = what["args"].as_object().context("no arguments")?;
                typed(word("name"), call, what["password"] == true);
                Ok(())
            }
            _ => bail!("no such write"),
        }
    }

    /// The lines with a number in place of each name and a word in place of each time.
    fn plain(text: &str) -> String {
        let mut plain = text.to_owned();
        for (number, line) in text.lines().enumerate() {
            let Ok(line) = serde_json::from_str::<Value>(line) else {
                continue;
            };
            for (name, new) in [
                ("uuid", format!("<{number}>")),
                ("timestamp", "<time>".into()),
            ] {
                if let Some(old) = line[name].as_str() {
                    plain = plain.replace(old, &new);
                }
            }
        }
        plain
    }

    /// `tests/test_webchat_engine_cases.py` holds Python to the same.
    #[test]
    fn a_request_is_kept_as_in_python() -> anyhow::Result<()> {
        let cases: Value = serde_json::from_str(CASES)?;
        let cases: Vec<Case> = serde_json::from_value(cases["transcripts"].clone())?;
        assert!(!cases.is_empty());
        for case in cases {
            let place = Place::new()?;
            if !case.before.is_empty() {
                fs::write(place.file(TRANSCRIPT), &case.before)?;
            }
            if !case.cold.is_empty() {
                fs::write(place.file(COLD), unhex(&case.cold)?)?;
            }
            let transcript = place.transcript()?;
            for (how, what) in &case.writes {
                write(&transcript, how, what)?;
            }
            let kept = fs::read_to_string(place.file(TRANSCRIPT))?;
            assert_eq!(plain(&kept), case.after);
            assert!(!place.file(COLD).exists());
        }
        Ok(())
    }

    #[test]
    fn a_picture_is_kept_once_and_a_link_is_never_written_through() -> anyhow::Result<()> {
        let place = Place::new()?;
        let picture = || Picture {
            name: "a.png".into(),
            mime: "image/png".into(),
            data: b"a picture".to_vec(),
        };
        let transcript = place.transcript()?;
        transcript.request("look", &[picture(), picture()])?;
        transcript.request("again", &[picture()])?;
        let folder = place.profile.path().join(TRANSCRIPTS);
        assert_eq!(fs::read_dir(folder.join(PICTURES))?.count(), 1);
        let away = place.profile.path().join("away");
        fs::write(&away, "kept")?;
        fs::remove_file(place.file(TRANSCRIPT))?;
        symlink(&away, place.file(TRANSCRIPT))?;
        assert!(transcript.reply("words", Duration::ZERO).is_err());
        assert_eq!(fs::read_to_string(&away)?, "kept");
        fs::remove_dir_all(&folder)?;
        symlink(place.profile.path(), &folder)?;
        assert!(place.transcript().is_err());
        assert!(Transcript::of(place.profile.path(), "../away").is_err());
        Ok(())
    }

    #[test]
    fn a_long_line_is_found_and_a_long_text_cut() -> anyhow::Result<()> {
        let place = Place::new()?;
        let transcript = place.transcript()?;
        let long = "é".repeat(LONGEST + 1);
        transcript.reply(&long, Duration::ZERO)?;
        transcript.reply("short", Duration::ZERO)?;
        let kept = fs::read_to_string(place.file(TRANSCRIPT))?;
        let lines = kept.lines().map(serde_json::from_str::<Value>);
        let [first, second] = &lines.collect::<Result<Vec<_>, _>>()?[..] else {
            bail!("not two lines");
        };
        assert_eq!(second["parentUuid"], first["uuid"]);
        let text = first["content"].as_str().unwrap_or_default();
        assert_eq!(text.chars().count(), LONGEST + 1 + CUT.len());
        assert_eq!(first["uuid"].as_str().map(str::len), Some(36));
        Ok(())
    }

    /// Its length alone must not make it slow, and one that is too long is none of ours.
    #[test]
    fn a_line_without_end_holds_up_nobody() -> anyhow::Result<()> {
        let place = Place::new()?;
        let transcript = place.transcript()?;
        transcript.reply(&"x".repeat(200_000), Duration::ZERO)?;
        let file = File::options()
            .read(true)
            .write(true)
            .open(place.file(TRANSCRIPT))?;
        assert!(last_line(&file, 300_000)?.uuid.is_some());
        assert!(last_line(&file, 100_000)?.uuid.is_none());
        let long = 3 * LONGEST_LINE;
        file.set_len(long)?;
        let began = Instant::now();
        assert!(last_line(&file, long)?.uuid.is_none());
        assert!(began.elapsed() < Duration::from_secs(30));
        transcript.reply("more", Duration::ZERO)?;
        assert!(last_line(&file, LONGEST_LINE)?.uuid.is_some());
        Ok(())
    }

    #[test]
    fn only_a_session_has_a_transcript_and_only_the_user_may_read_it() -> anyhow::Result<()> {
        let place = Place::new()?;
        for name in [
            "../away",
            "",
            "20260102-030405-0a1b2c/x",
            "20260102-030405-0a1b2",
        ] {
            assert!(
                Transcript::of(place.profile.path(), name).is_err(),
                "{name}"
            );
        }
        // As it mostly is, not as strict as whoever runs this test may have it.
        umask(Mode::WGRP | Mode::WOTH);
        for is_restored in [false, true] {
            let place = Place::new()?;
            if is_restored {
                fs::write(place.file(COLD), COLD_WORDS)?;
            }
            let picture = Picture {
                name: "a.png".into(),
                mime: "image/png".into(),
                data: b"a picture".to_vec(),
            };
            place.transcript()?.request("look", &[picture])?;
            let folder = place.profile.path().join(TRANSCRIPTS);
            let mut files = 0;
            for at in [folder.join(PICTURES), folder] {
                for file in fs::read_dir(at)? {
                    let file = file?;
                    if file.file_type()?.is_file() {
                        let mode = file.metadata()?.permissions().mode();
                        assert_eq!(mode & 0o777, 0o600, "{:?}", file.file_name());
                        files += 1;
                    }
                }
            }
            assert_eq!(files, 3, "the picture, the lock and the transcript");
        }
        Ok(())
    }

    #[test]
    fn nothing_but_a_file_is_a_transcript() -> anyhow::Result<()> {
        let place = Place::new()?;
        let transcript = place.transcript()?;
        let at = place.file(TRANSCRIPT);
        mknodat(CWD, &at, FileType::Fifo, PRIVATE, 0)?;
        let written = transcript.reply("words", Duration::ZERO);
        assert_eq!(
            written.unwrap_err().to_string(),
            "no transcript at its name"
        );
        fs::remove_file(&at)?;
        transcript.reply("words", Duration::ZERO)
    }

    #[test]
    fn what_is_too_long_to_be_a_transcript_is_not_restored() -> anyhow::Result<()> {
        let place = Place::new()?;
        fs::write(place.file(COLD), COLD_WORDS)?;
        let transcript = place.transcript()?;
        let whole = "herons\n".repeat(100);
        for most in [10, whole.len() as u64 - 1] {
            assert!(transcript.restore(most).is_err());
            assert!(!place.file(TRANSCRIPT).exists());
            assert!(place.file(COLD).exists());
        }
        let folder = place.profile.path().join(TRANSCRIPTS);
        assert_eq!(fs::read_dir(folder)?.count(), 1, "a part of it was left");
        transcript.restore(whole.len() as u64)?;
        assert_eq!(fs::read_to_string(place.file(TRANSCRIPT))?, whole);
        assert!(!place.file(COLD).exists());
        Ok(())
    }

    /// The Python server takes both locks too: one while it puts another file in place of the
    /// transcript, the other while it writes in it.
    #[test]
    fn nothing_is_written_while_another_program_holds_either_lock() -> anyhow::Result<()> {
        let place = Place::new()?;
        place.transcript()?.reply("words", Duration::ZERO)?;
        let folder = place.profile.path().join(TRANSCRIPTS);
        let lines = || fs::read_to_string(place.file(TRANSCRIPT)).map(|it| it.lines().count());
        for (at, name) in [
            format!(".{SESSION}.lock"),
            format!("{SESSION}.{TRANSCRIPT}"),
        ]
        .iter()
        .enumerate()
        {
            let held = File::open(folder.join(name))?;
            held.lock()?;
            thread::scope(|scope| {
                let writes = scope.spawn(|| place.transcript()?.reply("words", Duration::ZERO));
                thread::sleep(Duration::from_millis(200));
                assert_eq!(lines()?, at + 1, "{name}");
                held.unlock()?;
                writes.join().map_err(|_| anyhow::anyhow!("panicked"))?
            })?;
            assert_eq!(lines()?, at + 2, "{name}");
            // One that is held for long is given up.
            held.lock()?;
            let began = Instant::now();
            assert!(hold(&File::open(folder.join(name))?, PATIENCE).is_err());
            assert!(began.elapsed() < PATIENCE * 3);
        }
        Ok(())
    }

    #[test]
    fn who_writes_waits_for_who_does_already() -> anyhow::Result<()> {
        let place = Place::new()?;
        thread::scope(|scope| {
            let writers = [0; 4].map(|_| {
                scope.spawn(|| {
                    // A busy computer may keep one waiting for long.
                    let transcript = Transcript {
                        patience: PATIENCE * 30,
                        ..place.transcript()?
                    };
                    (0..20).try_for_each(|_| transcript.reply("words", Duration::ZERO))
                })
            });
            for writer in writers {
                writer.join().map_err(|_| anyhow::anyhow!("panicked"))??;
            }
            anyhow::Ok(())
        })?;
        let kept = fs::read_to_string(place.file(TRANSCRIPT))?;
        let mut before = Value::Null;
        let lines = kept.lines().map(|line| {
            let line: Value = serde_json::from_str(line)?;
            assert_eq!(line["parentUuid"], before);
            before = line["uuid"].clone();
            anyhow::Ok(())
        });
        assert_eq!(lines.collect::<Result<Vec<_>, _>>()?.len(), 80);
        Ok(())
    }

    #[test]
    fn a_quiet_transcript_is_compressed_and_comes_back_for_the_next_line() -> anyhow::Result<()> {
        let place = Place::new()?;
        let transcript = place.transcript()?;
        assert!(transcript.freeze(SystemTime::now()).is_err());
        transcript.request(&"herons ".repeat(1000), &[])?;
        transcript.reply("words", Duration::ZERO)?;
        let whole = fs::read(place.file(TRANSCRIPT))?;
        let written = fs::metadata(place.file(TRANSCRIPT))?.modified()?;
        assert!(!transcript.freeze(written - Duration::from_secs(1))?);
        assert!(!place.file(COLD).exists());
        assert!(transcript.freeze(written)?);
        assert!(!place.file(TRANSCRIPT).exists());
        let about = fs::metadata(place.file(COLD))?;
        assert!(about.len() * 5 < whole.len() as u64);
        assert_eq!(about.permissions().mode() & 0o777, 0o600);
        transcript.thaw()?;
        assert_eq!(fs::read(place.file(TRANSCRIPT))?, whole);
        assert!(!place.file(COLD).exists());
        transcript.thaw()?; // there is nothing to do
        assert!(transcript.freeze(SystemTime::now())?);
        transcript.reply("more", Duration::ZERO)?;
        let kept = fs::read(place.file(TRANSCRIPT))?;
        assert!(kept.starts_with(&whole) && kept.len() > whole.len());
        Ok(())
    }

    #[test]
    fn what_is_no_transcript_is_not_compressed() -> anyhow::Result<()> {
        let place = Place::new()?;
        let transcript = place.transcript()?;
        let away = place.profile.path().join("away");
        fs::write(&away, "kept")?;
        symlink(&away, place.file(TRANSCRIPT))?;
        assert!(transcript.freeze(SystemTime::now()).is_err());
        assert_eq!(fs::read_to_string(&away)?, "kept");
        fs::remove_file(place.file(TRANSCRIPT))?;
        mknodat(CWD, place.file(TRANSCRIPT), FileType::Fifo, PRIVATE, 0)?;
        assert!(!transcript.freeze(SystemTime::now()).unwrap_or_default());
        fs::remove_file(place.file(TRANSCRIPT))?;
        // It could not be restored again.
        File::create(place.file(TRANSCRIPT))?.set_len(MOST_RESTORED + 1)?;
        assert!(!transcript.freeze(SystemTime::now())?);
        assert!(place.file(TRANSCRIPT).exists() && !place.file(COLD).exists());
        Ok(())
    }

    /// Nothing that is written while it is compressed may be lost.
    #[test]
    fn every_line_stays_when_it_is_compressed_all_the_while() -> anyhow::Result<()> {
        let place = Place::new()?;
        let is_done = AtomicBool::new(false);
        let frozen = thread::scope(|scope| {
            let freezer = scope.spawn(|| {
                let transcript = place.transcript()?;
                let mut frozen = 0;
                while !is_done.load(Ordering::Relaxed) {
                    frozen += usize::from(transcript.freeze(SystemTime::now()).unwrap_or(false));
                }
                anyhow::Ok(frozen)
            });
            // A busy computer may keep one waiting for long.
            let transcript = Transcript {
                patience: PATIENCE * 30,
                ..place.transcript()?
            };
            let written = (0..300).try_for_each(|number| {
                thread::sleep(Duration::from_micros(number % 7 * 300));
                transcript.reply("words", Duration::ZERO)
            });
            is_done.store(true, Ordering::Relaxed);
            written?;
            freezer.join().map_err(|_| anyhow::anyhow!("panicked"))?
        })?;
        assert!(frozen > 0);
        place.transcript()?.thaw()?;
        let kept = fs::read_to_string(place.file(TRANSCRIPT))?;
        assert_eq!(kept.lines().count(), 300);
        Ok(())
    }

    #[test]
    fn a_text_that_is_far_too_long_is_shortened_and_still_seen_to_be_cut() {
        let mut text = "é".repeat(LONGEST + 9);
        shorten(&mut text);
        assert_eq!(text.chars().count(), LONGEST + 1);
        assert!(cut(&text).ends_with(CUT));
        shorten(&mut text);
        assert_eq!(text.chars().count(), LONGEST + 1);
    }
}
