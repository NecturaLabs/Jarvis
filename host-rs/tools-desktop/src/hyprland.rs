//! Hyprland's own socket, which `hyprctl` uses too: a request in one piece, and the whole answer.
//!
//! After `src/ipc/s1` of Hyprland 0.57.2. It reads what has arrived as the request, so a request is
//! sent at once, and closes the connection after its answer.

use std::{
    io::{self, Read as _, Write as _},
    os::unix::net::UnixStream,
    path::Path,
};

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

fn ask(socket: &Path, request: &str) -> io::Result<Vec<u8>> {
    let limits = &FACTS.limits;
    let mut stream = reach(socket)?;
    stream.set_read_timeout(Some(limits.answer()))?;
    stream.set_write_timeout(Some(limits.answer()))?;
    stream.write_all(request.as_bytes())?;
    let mut answer = Vec::new();
    stream
        .take(limits.answer_bytes + 1)
        .read_to_end(&mut answer)?;
    if answer.len() as u64 > limits.answer_bytes {
        return Err(io::ErrorKind::FileTooLarge.into());
    }
    Ok(answer)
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
