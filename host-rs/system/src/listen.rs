//! Where the programs of a scope listen for connections, and whose program is at the end of one.

use std::{
    collections::{BTreeSet, HashSet},
    fs,
    net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr},
    path::{Path, PathBuf},
};

use rustix::process::getuid;

use crate::scope::ask;

/// The system's tables of its TCP sockets.
const TABLES: [&str; 2] = ["/proc/net/tcp", "/proc/net/tcp6"];
/// The states of a socket that listens and of one that is connected, in these tables.
const LISTENS: &str = "0A";
const CONNECTED: &str = "01";
/// How often a connection is looked for. The system gives a table piece by piece, and one that
/// stands there may be left out of a reading while others come and go.
const LOOKS: usize = 3;

/// The control group of a scope, while it is there.
pub fn group(unit: &str) -> Option<PathBuf> {
    let scope = format!("{unit}.scope");
    let (_, said) = ask(&["show", "--property=ControlGroup", "--value", &scope])?;
    let group = said.trim().strip_prefix('/')?;
    (!group.is_empty()).then(|| Path::new("/sys/fs/cgroup").join(group))
}

/// Where the programs in a control group listen by TCP. What cannot be read counts as nothing.
pub fn listeners(group: &Path) -> BTreeSet<SocketAddr> {
    let programs = fs::read_to_string(group.join("cgroup.procs")).unwrap_or_default();
    let sockets: HashSet<String> = programs.lines().flat_map(sockets).collect();
    tables()
        .flat_map(|table| listed(&table, &sockets))
        .collect()
}

/// Whether a program of this user has the other end of a connection on this computer: the end at
/// `theirs`, connected to `ours`. One that is gone, or that cannot be looked up, is not the user's.
pub fn is_own(theirs: SocketAddr, ours: SocketAddr) -> bool {
    has_owner(getuid().as_raw(), theirs, ours, tables)
}

/// Whether the connection is this user's, by any of a few readings of the tables.
fn has_owner<T: Iterator<Item = String>>(
    user: u32,
    from: SocketAddr,
    to: SocketAddr,
    mut read: impl FnMut() -> T,
) -> bool {
    (0..LOOKS)
        .find_map(|_| read().find_map(|table| owner(&table, from, to)))
        .is_some_and(|owner| owner == user)
}

fn tables() -> impl Iterator<Item = String> {
    TABLES
        .iter()
        .filter_map(|table| fs::read_to_string(table).ok())
}

/// The number of the user whose socket at `from` is connected to `to`, by one of the tables.
fn owner(table: &str, from: SocketAddr, to: SocketAddr) -> Option<u32> {
    let rows = table.lines().skip(1);
    let mut owners = rows.filter_map(|row| {
        let row: Vec<&str> = row.split_whitespace().collect();
        let ends = (end(row.get(1)?)?, end(row.get(2)?)?);
        let is_it = *row.get(3)? == CONNECTED && ends == (from, to);
        is_it.then(|| row.get(7)?.parse().ok())?
    });
    owners.next()
}

/// One end of a connection. A program may reach an IPv4 address by a socket for IPv6.
fn end(written: &str) -> Option<SocketAddr> {
    let end = place(written)?;
    Some(SocketAddr::new(end.ip().to_canonical(), end.port()))
}

/// The sockets that a program holds open, by number.
fn sockets(program: &str) -> Vec<String> {
    let Ok(files) = fs::read_dir(format!("/proc/{program}/fd")) else {
        return Vec::new();
    };
    files
        .filter_map(|file| {
            let to = fs::read_link(file.ok()?.path()).ok()?;
            let socket = to.to_str()?.strip_prefix("socket:[")?.strip_suffix(']')?;
            Some(socket.to_owned())
        })
        .collect()
}

/// The addresses in one of the system's tables that `sockets` listen on.
fn listed(table: &str, sockets: &HashSet<String>) -> Vec<SocketAddr> {
    let rows = table.lines().skip(1);
    rows.filter_map(|row| {
        let row: Vec<&str> = row.split_whitespace().collect();
        let (address, state, socket) = (row.get(1)?, row.get(3)?, row.get(9)?);
        if *state != LISTENS || !sockets.contains(*socket) {
            return None;
        }
        place(address)
    })
    .collect()
}

/// An address and its port as the tables write them.
fn place(written: &str) -> Option<SocketAddr> {
    let (address, port) = written.split_once(':')?;
    let port = u16::from_str_radix(port, 16).ok()?;
    Some(SocketAddr::new(read(address)?, port))
}

/// An address as the tables write it: words of 32 bits, each in the computer's own order of bytes.
fn read(address: &str) -> Option<IpAddr> {
    let word = |at: usize| {
        let word = u32::from_str_radix(address.get(at * 8..at * 8 + 8)?, 16).ok()?;
        Some(word.to_ne_bytes())
    };
    match address.len() {
        8 => Some(Ipv4Addr::from(word(0)?).into()),
        32 => {
            let words = [word(0)?, word(1)?, word(2)?, word(3)?];
            let bytes: [u8; 16] = words.concat().try_into().ok()?;
            Some(Ipv6Addr::from(bytes).into())
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::net::{Shutdown, TcpListener, TcpStream};

    use super::*;

    #[test]
    fn a_program_is_found_where_it_listens() {
        let four = TcpListener::bind("127.0.0.1:0").unwrap();
        let wide = TcpListener::bind("[::]:0").unwrap();
        let other = TcpListener::bind("127.0.0.1:0").unwrap();
        let held: Vec<_> = sockets("self");
        assert!(held.len() >= 3);
        let all: HashSet<String> = held.into_iter().collect();
        let mut found = Vec::new();
        for table in tables() {
            found.extend(listed(&table, &all));
        }
        for listener in [four, wide, other] {
            assert!(found.contains(&listener.local_addr().unwrap()));
        }
        let none = listed(
            &fs::read_to_string("/proc/net/tcp").unwrap(),
            &HashSet::new(),
        );
        assert!(none.is_empty());
    }

    #[test]
    fn a_connection_of_the_user_is_their_own_until_it_ends() {
        // One that listens for both kinds is reached at the IPv4 address by a socket for IPv6 too.
        for address in ["127.0.0.1", "::ffff:127.0.0.1"] {
            let here = TcpListener::bind("127.0.0.1:0").unwrap();
            let ours = here.local_addr().unwrap();
            let other = TcpStream::connect((address, ours.port())).unwrap();
            let (_end, theirs) = here.accept().unwrap();

            assert!(is_own(theirs, ours), "{address}");
            assert!(!is_own(theirs, SocketAddr::new(ours.ip(), 1)));
            // A program that another test starts just now holds a copy, which outlasts a mere drop.
            other.shutdown(Shutdown::Both).unwrap();
            assert!(!is_own(theirs, ours), "{address}");
        }
    }

    #[test]
    fn a_connection_belongs_to_the_user_in_its_own_row() {
        let table = "  sl  local_address rem_address st tx_queue:rx_queue tr:when retrnsmt uid\n\
            0: 0100007F:223D 0100007F:C642 01 0:0 0:0 0 1000 0 1\n\
            1: 0100007F:C642 0100007F:223D 01 0:0 0:0 0 1001 0 2\n\
            2: 0100007F:C643 0100007F:223D 06 0:0 0:0 0 0 0 0\n\
            3: 0100007F:C644 0100007F:223E 01 0:0 0:0 0 1000 0 3\n";
        let at = |port| SocketAddr::from((Ipv4Addr::LOCALHOST, port));
        let owner = |port| owner(table, at(port), at(0x223D));

        assert_eq!(owner(0xC642), Some(1001));
        // Ended, connected elsewhere, and not there.
        assert_eq!([0xC643, 0xC644, 0xC645].map(owner), [None; 3]);
    }

    #[test]
    fn a_connection_that_one_reading_leaves_out_is_looked_for_again() {
        let row = |user| format!("  sl\n 1: 0100007F:C642 0100007F:223D 01 0:0 0:0 0 {user} 0 2\n");
        let at = |port| SocketAddr::from((Ipv4Addr::LOCALHOST, port));
        let found = |readings: &[String]| {
            let mut left = readings.iter().cloned();
            has_owner(1000, at(0xC642), at(0x223D), || left.next().into_iter())
        };

        assert!(found(&[String::new(), row(1000)]));
        // The first one that is there says whose it is.
        assert!(!found(&[row(1001), row(1000)]));
        assert!(!found(&vec![String::new(); LOOKS]));
    }

    #[test]
    fn a_group_that_is_gone_listens_nowhere() {
        assert!(listeners(Path::new("/nonexistent")).is_empty());
        assert_eq!(read("0100007F"), Some(Ipv4Addr::LOCALHOST.into()));
        assert_eq!(
            read("00000000000000000000000001000000"),
            Some(Ipv6Addr::LOCALHOST.into())
        );
        assert_eq!(read("01"), None);
    }
}
