//! Where the programs of a scope listen for connections.

use std::{
    collections::{BTreeSet, HashSet},
    fs,
    net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr},
    path::{Path, PathBuf},
};

use crate::scope::ask;

/// The state of a socket that listens, in the tables below.
const LISTENS: &str = "0A";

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
    ["/proc/net/tcp", "/proc/net/tcp6"]
        .iter()
        .filter_map(|table| fs::read_to_string(table).ok())
        .flat_map(|table| listed(&table, &sockets))
        .collect()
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
        let (address, port) = address.split_once(':')?;
        Some(SocketAddr::new(
            read(address)?,
            u16::from_str_radix(port, 16).ok()?,
        ))
    })
    .collect()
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

    use std::net::TcpListener;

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
        for table in ["/proc/net/tcp", "/proc/net/tcp6"] {
            found.extend(listed(&fs::read_to_string(table).unwrap(), &all));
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
