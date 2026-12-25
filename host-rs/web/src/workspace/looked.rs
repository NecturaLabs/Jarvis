//! What an uploaded file is. An archive or a picture that somebody made is opened by a process of its own,
//! which sees no folder, has no network and little memory, and gets the bytes on its input (ADR 0093). This
//! server only passes them on.

use std::{
    ffi::OsString,
    fs::File,
    io::{self, Read, Seek as _, SeekFrom, Write as _},
    os::fd::{AsFd as _, OwnedFd},
    process::{ExitCode, Stdio},
    thread,
    time::Duration,
};

use jarvis_contracts::{CHOICES, Json, TEXTS};
use jarvis_kinds::{Kept, Refusal, listed};
use jarvis_pictures::{self as pictures, Picture};
use jarvis_system::scope::launcher;
use rustix::process::{Resource, Rlimit, setrlimit};
use serde_json::{Value, json};
use tokio::{runtime::Handle, sync::Semaphore};

use super::LARGEST_FILE;
use crate::engine::sandbox::{BASH, BWRAP, CLOSES, ISOLATED, Line, wait};

/// The word that this program is started with.
pub const WORD: &str = "look";
const PICTURE: &str = "picture";
/// What a picture is made into.
const MADE: [&str; 2] = CHOICES.at("reply_picture_type").list();
const PROGRAM: &str = "/jarvis-web";
const SAID: Json = TEXTS.at("kinds");
/// How long one may take with the sandbox around it. The look itself ends before that.
const LONGEST: Duration = Duration::from_secs(30);
const MEMORY: u64 = 1024 * 1024 * 1024;
const PROCESSOR_S: u64 = 20;
/// The first line of its answer: names, and what there is to say.
const LONGEST_LINE: usize = 64 * 1024;
/// Each holds a file and perhaps the same without its programs.
static AT_ONCE: Semaphore = Semaphore::const_new(2);

/// What becomes of a file.
#[derive(Debug, PartialEq)]
pub enum Looked {
    Fine,
    /// An archive without the programs in it, and what is said of them.
    Anew(Vec<u8>, String),
    /// Why it does not pass.
    Refused(String),
}

/// What is said when nobody could tell what a file is. It does not pass then.
pub const NOT_CHECKED: (u16, &str) = (503, SAID.at("not_checked").words());

/// Looks at a file that comes in. An archive may lose the programs in it.
pub fn keep(name: &str, bytes: &[u8]) -> io::Result<Looked> {
    if is_text(bytes) {
        return Ok(Looked::Fine);
    }
    answered(name, &given("keep", name, bytes)?)
}

/// Reads a picture and makes it anew from its pixels, or says why it is none.
pub fn picture(bytes: &[u8]) -> io::Result<Result<Picture, String>> {
    pictured(&given(PICTURE, "", bytes)?)
}

/// Has the program look at `bytes`.
fn given(how: &str, name: &str, bytes: &[u8]) -> io::Result<Vec<u8>> {
    let (input, mut from) = io::pipe()?;
    thread::scope(|all| {
        all.spawn(move || from.write_all(bytes)); // it may end before it read all
        asked(how, name, input.into())
    })
}

/// Looks at a file that leaves for a computer, as it is.
pub fn look(name: &str, mut file: File) -> io::Result<Looked> {
    file.seek(SeekFrom::Start(0))?;
    answered(name, &asked("see", name, file.into())?)
}

/// Text runs nothing by itself, whatever its name says.
fn is_text(bytes: &[u8]) -> bool {
    let is_written =
        |byte: &u8| *byte >= b' ' || matches!(byte, b'\t' | b'\n' | b'\r' | b'\x0c' | b'\x1b');
    bytes.iter().all(is_written) && std::str::from_utf8(bytes).is_ok()
}

fn odd() -> io::Error {
    io::ErrorKind::InvalidData.into()
}

/// Its line, and the bytes behind that.
fn parts(said: &[u8]) -> io::Result<(Value, &[u8])> {
    let mut start = said.iter().take(LONGEST_LINE);
    let end = start.position(|byte| *byte == b'\n').ok_or_else(odd)?;
    Ok((serde_json::from_slice(&said[..end])?, &said[end + 1..]))
}

fn pictured(said: &[u8]) -> io::Result<Result<Picture, String>> {
    let (line, bytes) = parts(said)?;
    if let Some(why) = line["refused"].as_str() {
        return Ok(Err(why.to_owned()));
    }
    let side = |name: &str| line[name].as_u64().and_then(|side| side.try_into().ok());
    let mime = MADE.into_iter().find(|mime| line["mime"] == **mime);
    let is_whole = line["bytes"].as_u64() == Some(bytes.len() as u64);
    let (Some(mime), Some(width), Some(height), true) =
        (mime, side("width"), side("height"), is_whole)
    else {
        return Err(odd());
    };
    let bytes = bytes.to_vec();
    Ok(Ok(Picture {
        mime,
        bytes,
        width,
        height,
    }))
}

fn answered(name: &str, said: &[u8]) -> io::Result<Looked> {
    let (line, rest) = parts(said)?;
    if let Some(why) = line["refused"].as_str() {
        return Ok(Looked::Refused(why.to_owned()));
    }
    let left_out = line["left_out"].as_array().ok_or_else(odd)?;
    let names = left_out.iter().filter_map(Value::as_str).map(str::to_owned);
    let names: Vec<_> = names.collect();
    if names.is_empty() {
        return Ok(Looked::Fine);
    }
    let words = SAID.at("left_out").words().replace("{name}", name);
    let words = words.replace("{names}", &listed(&names));
    Ok(Looked::Anew(rest.to_vec(), words))
}

/// Has the program say what the file on its input is.
fn asked(how: &str, name: &str, input: Stdio) -> io::Result<Vec<u8>> {
    let turn = Handle::try_current()
        .ok()
        .map(|here| here.block_on(AT_ONCE.acquire()));
    let mut line = Line::default();
    line.add([BWRAP])
        .add(ISOLATED)
        .add(["--ro-bind", "/usr", "/usr"]);
    for path in ["/lib", "/lib64"] {
        line.add(["--ro-bind-try", path, path]);
    }
    line.mount("--ro-bind", &std::env::current_exe()?, PROGRAM);
    line.add([PROGRAM, WORD, how, name]);
    let mut child = launcher(BASH)
        .args(["-c", CLOSES, "jarvis", "2"])
        .args(line.0)
        .stdin(input)
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let said = child.stdout.take().ok_or(io::ErrorKind::BrokenPipe)?;
    let most = LARGEST_FILE + LONGEST_LINE;
    // It dies with the thread that started it, which is why another one reads.
    let said = thread::scope(|all| {
        let reads = all.spawn(move || {
            let mut read = Vec::new();
            said.take(most as u64).read_to_end(&mut read).map(|_| read)
        });
        wait(&child, LONGEST);
        let _ = child.kill();
        let _ = child.wait();
        reads.join()
    });
    drop(turn);
    said.map_err(|_| io::Error::other("nobody read it"))?
}

/// `jarvis-web look keep|see|picture NAME`: reads a file, and writes one line about it. After that comes the
/// archive without the programs in it, if some are left out, or the picture made anew.
pub fn serve() -> ExitCode {
    let words: Vec<OsString> = std::env::args_os().skip(2).collect();
    let [how, name] = &*words else {
        return ExitCode::FAILURE;
    };
    let name = name.to_string_lossy();
    match said(&how.to_string_lossy(), &name) {
        Ok(()) => ExitCode::SUCCESS,
        Err(_) => ExitCode::FAILURE,
    }
}

fn said(how: &str, name: &str) -> io::Result<()> {
    for (what, most) in [
        (Resource::As, MEMORY),
        (Resource::Cpu, PROCESSOR_S),
        (Resource::Fsize, 0),
        (Resource::Core, 0),
        (Resource::Nproc, 0),
    ] {
        let limit = Rlimit {
            current: Some(most),
            maximum: Some(most),
        };
        setrlimit(what, limit)?;
    }
    let input: OwnedFd = io::stdin().as_fd().try_clone_to_owned()?;
    let mut input = File::from(input);
    let line = |line: Value| format!("{line}\n");
    let mut out = io::stdout().lock();
    let mut whole = || {
        let mut bytes = Vec::new();
        let read = (&mut input)
            .take(LARGEST_FILE as u64 + 1)
            .read_to_end(&mut bytes);
        read.map(|_| bytes)
    };
    let kept = match how {
        PICTURE => {
            let told = match pictures::prepare(&whole()?) {
                Ok(made) => {
                    let size = made.bytes.len();
                    let told = json!({"mime": made.mime, "width": made.width, "height": made.height, "bytes": size});
                    (told, made.bytes)
                }
                Err(why) => (json!({"refused": why.words()}), Vec::new()),
            };
            out.write_all(line(told.0).as_bytes())?;
            out.write_all(&told.1)?;
            return out.flush();
        }
        "keep" => jarvis_kinds::keep(name, &whole()?),
        _ => jarvis_kinds::look(name, &mut input).map(|()| Kept::default()),
    };
    match kept {
        Ok(kept) => {
            out.write_all(line(json!({"left_out": kept.left_out})).as_bytes())?;
            out.write_all(&kept.anew.unwrap_or_default())?;
        }
        Err(why) => {
            let is_program = matches!(why, Refusal::Program(_) | Refusal::Holds(_));
            let told = json!({"refused": why.words(name), "is_program": is_program});
            out.write_all(line(told).as_bytes())?;
        }
    }
    out.flush()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_picture_comes_whole_or_not_at_all() {
        let read = |said: &[u8]| pictured(said).ok();
        let head = b"{\"mime\":\"image/png\",\"width\":2,\"height\":3,\"bytes\":4}\n";
        let made = read(&[head.as_slice(), b"\x89PNG"].concat());
        let made = made.unwrap().unwrap();
        assert_eq!(
            (made.mime, made.width, made.height, &*made.bytes),
            ("image/png", 2, 3, b"\x89PNG".as_slice())
        );
        assert!(read(&[head.as_slice(), b"\x89PN"].concat()).is_none());
        assert_eq!(
            read(b"{\"refused\":\"No.\"}\n").unwrap().err(),
            Some("No.".to_owned())
        );
        assert!(read(b"{\"mime\":\"text/html\",\"width\":2,\"height\":3,\"bytes\":0}\n").is_none());
    }

    #[test]
    fn its_answer_is_read_with_the_archive_behind_it() {
        let read = |said: &[u8]| answered("a.zip", said).ok();
        assert_eq!(read(b"{\"left_out\":[]}\n"), Some(Looked::Fine));
        let words = "Left out of a.zip, because programs are not kept: b.exe".to_owned();
        let anew = Looked::Anew(b"PK\n\n".to_vec(), words);
        assert_eq!(read(b"{\"left_out\":[\"b.exe\"]}\nPK\n\n"), Some(anew));
        let refused = Looked::Refused("No.".to_owned());
        assert_eq!(read(b"{\"refused\":\"No.\"}\n"), Some(refused));
        for odd in [b"".as_slice(), b"{\"left_out\":[]}", b"{}\n", b"no\n"] {
            assert_eq!(read(odd), None);
        }
    }
}
