//! The parts of Jarvis that run, at their sockets.

use std::{
    env, io,
    os::unix::net::UnixStream,
    path::{Path, PathBuf},
};

use rustix::net::{self, AddressFamily, SocketAddrUnix, SocketFlags, SocketType, socket_with};

/// Where the socket called `name` lies.
pub fn socket(name: &str) -> PathBuf {
    let runtime = env::var_os("XDG_RUNTIME_DIR").map(PathBuf::from);
    let runtime = runtime
        .filter(|folder| folder.is_absolute())
        .unwrap_or_else(|| {
            PathBuf::from(format!("/run/user/{}", rustix::process::getuid().as_raw()))
        });
    runtime.join("jarvis-host").join(name)
}

/// Opens a socket without a wait, which has no end when too many wait there already. `WouldBlock` for
/// one that has no room for one more.
pub fn connect(path: &Path) -> io::Result<UnixStream> {
    let flags = SocketFlags::NONBLOCK | SocketFlags::CLOEXEC;
    let socket = socket_with(AddressFamily::UNIX, SocketType::STREAM, flags, None)?;
    net::connect(&socket, &SocketAddrUnix::new(path)?)?;
    let service = UnixStream::from(socket);
    service.set_nonblocking(false)?;
    Ok(service)
}
