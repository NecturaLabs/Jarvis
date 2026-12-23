//! Hyprland's own socket, which `hyprctl` uses too: a request in one piece, and the whole answer.
//!
//! After `src/ipc/s1` of Hyprland 0.57.2. It reads what has arrived as the request, so a request is
//! sent at once, and closes the connection after its answer.

use std::{
    fmt::Write as _,
    io::{self, Read as _, Write as _},
    os::unix::net::UnixStream,
    path::Path,
    time::{Duration, Instant},
};

use jarvis_tools_web::text::is_printable;
use rustix::net::{AddressFamily, SocketAddrUnix, SocketFlags, SocketType, connect, socket_with};
use serde_json::{Map, Value};

use crate::facts::FACTS;

pub type Object = Map<String, Value>;

/// Asks for one `j/…` list. Nothing means that what is there is unknown, which is not an empty list.
pub fn listing(socket: Option<&Path>, request: &str) -> Option<Vec<Object>> {
    let answer = ask(socket?, request).ok()?;
    let Ok(Value::Array(found)) = serde_json::from_slice(&answer) else {
        return None;
    };
    let objects = found.into_iter().filter_map(|one| match one {
        Value::Object(object) => Some(object),
        _ => None,
    });
    Some(objects.collect())
}

/// What became of a command line that Hyprland was told to start.
pub enum Start {
    Taken,
    /// Nothing was started: it refused, or was never told.
    Not,
    /// It was told, and did not say.
    Unknown,
}

/// Has Hyprland start a command line. It takes one whose program cannot be started, too.
pub fn start(socket: Option<&Path>, command: &str) -> Start {
    let request = format!("eval hl.exec_cmd({})", quoted(command));
    let time = FACTS.limits.start();
    let Some(Ok(stream)) = socket.map(|socket| tell(socket, &request)) else {
        return Start::Not;
    };
    match read(stream, time).as_deref().map(<[u8]>::trim_ascii) {
        Ok(b"ok") => Start::Taken,
        Ok(b"") | Err(_) => Start::Unknown,
        Ok(_) => Start::Not,
    }
}

/// Has Hyprland run one Lua statement. False: it was not told, or refused. True is no proof: it says `ok`
/// for a window that is gone, and may have done what it did not answer. Look at the windows afterwards.
pub fn run(socket: Option<&Path>, lua: &str) -> bool {
    let request = format!("eval {lua}");
    let told = socket.map(|socket| tell(socket, &request));
    let Some(Ok(stream)) = told else {
        return false;
    };
    !read(stream, FACTS.limits.answer())
        .is_ok_and(|answer| !matches!(answer.trim_ascii(), b"" | b"ok"))
}

/// A text as Lua reads it, with every byte escaped that could end or bend it.
pub fn quoted(text: &str) -> String {
    let mut quoted = String::from('"');
    for c in text.chars() {
        if is_printable(c) && !matches!(c, '\\' | '"' | '\'') {
            quoted.push(c);
        } else {
            let mut bytes = [0; 4];
            for byte in c.encode_utf8(&mut bytes).bytes() {
                let _ = write!(quoted, "\\{byte:03}");
            }
        }
    }
    quoted + "\""
}

fn ask(socket: &Path, request: &str) -> io::Result<Vec<u8>> {
    read(tell(socket, request)?, FACTS.limits.answer())
}

/// Sends a request.
fn tell(socket: &Path, request: &str) -> io::Result<UnixStream> {
    let mut stream = reach(socket)?;
    stream.set_write_timeout(Some(FACTS.limits.answer()))?;
    stream.write_all(request.as_bytes())?;
    Ok(stream)
}

/// The whole answer, which may take `time` in all, however many pieces it comes in.
fn read(stream: UnixStream, time: Duration) -> io::Result<Vec<u8>> {
    let most = FACTS.limits.answer_bytes;
    let until = Instant::now() + time;
    let mut answer = Vec::new();
    Timed { stream, until }
        .take(most + 1)
        .read_to_end(&mut answer)?;
    if answer.len() as u64 > most {
        return Err(io::ErrorKind::FileTooLarge.into());
    }
    Ok(answer)
}

/// A socket that is read only `until` then.
struct Timed {
    stream: UnixStream,
    until: Instant,
}

impl io::Read for Timed {
    fn read(&mut self, piece: &mut [u8]) -> io::Result<usize> {
        let left = self.until.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(io::ErrorKind::TimedOut.into());
        }
        self.stream.set_read_timeout(Some(left))?;
        self.stream.read(piece)
    }
}

/// Connects at once or not at all: a Hyprland that hangs has a full queue, and would keep the call.
fn reach(socket: &Path) -> io::Result<UnixStream> {
    let flags = SocketFlags::CLOEXEC | SocketFlags::NONBLOCK;
    let made = socket_with(AddressFamily::UNIX, SocketType::STREAM, flags, None)?;
    connect(&made, &SocketAddrUnix::new(socket)?)?;
    let stream = UnixStream::from(made);
    stream.set_nonblocking(false)?;
    Ok(stream)
}

/// Which workspace a window or monitor lists: "3", or "special:jarvis". Its `address` says that. Its
/// `name` can be changed, and was both before Hyprland had the other.
pub fn workspace(listed: &Object, key: &str) -> Option<String> {
    let found = listed.get(key)?;
    let text = |key: &str| found.get(key)?.as_str().map(ToOwned::to_owned);
    text("address")
        .filter(|address| !address.is_empty())
        .or_else(|| text("name"))
}

#[cfg(test)]
mod tests {
    use super::quoted;

    /// The inside of a text as Lua reads it: `\\ddd` is one byte.
    fn read(quoted: &str) -> Vec<u8> {
        let mut inside = quoted[1..quoted.len() - 1].bytes();
        let mut bytes = Vec::new();
        while let Some(byte) = inside.next() {
            if byte == b'\\' {
                let digits: Vec<u8> = inside.by_ref().take(3).collect();
                bytes.push(str::from_utf8(&digits).unwrap().parse().unwrap());
            } else {
                bytes.push(byte);
            }
        }
        bytes
    }

    #[test]
    fn a_text_reads_back_and_cannot_be_broken_out_of() {
        for text in [
            "zero\u{200b}width",
            "line\u{2028}separator",
            "tab\there",
            "plain é and 中文",
            "a\" .. os.exit() .. \"",
            "line\nbreak",
            "back\\slash",
            "it's",
        ] {
            let quoted = quoted(text);
            assert_eq!(read(&quoted), text.as_bytes(), "{quoted}");
            let inside = &quoted[1..quoted.len() - 1];
            assert!(quoted.starts_with('"') && quoted.ends_with('"'));
            assert!(!inside.contains(['"', '\'', '\n']), "{quoted}");
        }
    }
}
