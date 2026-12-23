//! Which addresses a request from outside text may reach: public ones only.
//!
//! What page is opened is decided by text from outside, so it must never lead to this PC, the home
//! network or a cloud's metadata address. A name is resolved once for each connection, every
//! address it has must be public, and the connection goes to an address that was checked.

use std::{
    fmt,
    fs::File,
    io::{self, Read as _},
    net::{IpAddr, Ipv4Addr, Ipv6Addr},
    path::Path,
};

use jarvis_outgoing::public::translated;
pub use jarvis_outgoing::public::{Network, is_public};

use crate::facts::FACTS;

/// Why a destination is refused. The words may name the host, so they are for the log only.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Refusal {
    Port,
    Unresolved,
    SlowName,
    NotPublic,
    OwnNetwork,
    OwnNetworksUnknown,
    NotThisPc,
}

impl fmt::Display for Refusal {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        to.write_str(match self {
            Self::Port => "port",
            Self::Unresolved => "unresolved",
            Self::SlowName => "slow_name",
            Self::NotPublic => "not_public",
            Self::OwnNetwork => "own_network",
            Self::OwnNetworksUnknown => "own_networks_unknown",
            Self::NotThisPc => "not_this_pc",
        })
    }
}

/// As `is_public`, for an address in writing: one with a zone counts without it, and anything that is
/// not an address is not public.
pub fn is_public_text(address: &str) -> bool {
    let address = address.split_once('%').map_or(address, |(start, _)| start);
    address.parse().is_ok_and(is_public)
}

/// The networks this PC reaches without a router, and each address of its own.
pub struct OwnNetworks(Vec<Network>);

const VIA_ROUTER_OR_REJECTED: u32 = 0x2 | 0x200;

impl OwnNetworks {
    /// Reads Linux's routing tables, `/proc/net` outside tests.
    ///
    /// A route with no router is a network the PC is on, unless it is so wide that it is a VPN's
    /// share of the internet. A PC without IPv6 has neither of its two files; one alone missing, or
    /// anything unreadable, refuses the connection.
    pub fn read(folder: &Path) -> Result<Self, Refusal> {
        Self::parse(folder).map_err(|_| Refusal::OwnNetworksUnknown)
    }

    fn parse(folder: &Path) -> io::Result<Self> {
        let mut found = routes_v4(&text(folder, "route")?);
        own_v4(&text(folder, "fib_trie")?, &mut found)?;
        let v6 = |name| match text(folder, name) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
            read => read.map(Some),
        };
        match (v6("ipv6_route")?, v6("if_inet6")?) {
            (None, None) => {}
            (Some(routes), Some(addresses)) => {
                routes_v6(&routes, &mut found);
                own_v6(&addresses, &mut found);
            }
            _ => return Err(io::ErrorKind::NotFound.into()),
        }
        Ok(Self(found))
    }

    pub fn hold(&self, address: IpAddr) -> bool {
        let within = match address {
            IpAddr::V4(_) => None,
            IpAddr::V6(v6) => translated(v6)
                .or_else(|| v6.to_ipv4_mapped())
                .or_else(|| six_to_four(v6)),
        };
        self.0.iter().any(|network| {
            network.holds(address) || within.is_some_and(|v4| network.holds(v4.into()))
        })
    }
}

fn six_to_four(address: Ipv6Addr) -> Option<Ipv4Addr> {
    match address.octets() {
        [0x20, 0x02, a, b, c, d, ..] => Some(Ipv4Addr::new(a, b, c, d)),
        _ => None,
    }
}

fn text(folder: &Path, name: &str) -> io::Result<String> {
    let mut read = Vec::new();
    File::open(folder.join(name))?.read_to_end(&mut read)?;
    Ok(String::from_utf8_lossy(&read).into_owned())
}

fn hex(field: Option<&&str>) -> Option<u32> {
    u32::from_str_radix(field?, 16).ok()
}

/// `/proc/net/route` writes an address as the hex of its bytes in the machine's order.
fn v4_field(field: Option<&&str>) -> Option<u32> {
    Some(u32::from_be_bytes(hex(field)?.to_ne_bytes()))
}

fn routes_v4(table: &str) -> Vec<Network> {
    let route = |line: &str| {
        let fields: Vec<&str> = line.split_whitespace().collect();
        if hex(fields.get(3))? & VIA_ROUTER_OR_REJECTED != 0 || hex(fields.get(2))? != 0 {
            return None;
        }
        let mask = v4_field(fields.get(7))?;
        let bits = mask.leading_ones();
        (mask.count_ones() == bits).then_some(())?;
        let bits = u8::try_from(bits).ok()?;
        (bits >= FACTS.limits.widest_link_v4).then_some(Network {
            at: IpAddr::V4(Ipv4Addr::from_bits(v4_field(fields.get(1))?)),
            bits,
        })
    };
    table.lines().skip(1).filter_map(route).collect()
}

/// The addresses of this PC in the forwarding tables, each on the line above its `/32 host LOCAL`.
fn own_v4(table: &str, found: &mut Vec<Network>) -> io::Result<()> {
    let mut leaf = "";
    for line in table.lines() {
        let fields: Vec<&str> = line.split_whitespace().collect();
        match fields[..] {
            ["|--", address] => leaf = address,
            ["|--", ..] => return Err(io::ErrorKind::InvalidData.into()),
            ["/32", "host", "LOCAL"] if !leaf.is_empty() => {
                let at = leaf.parse().map_err(|_| io::ErrorKind::InvalidData)?;
                found.push(Network { at, bits: 32 });
            }
            _ => {}
        }
    }
    Ok(())
}

fn v6_field(field: Option<&&str>) -> Option<IpAddr> {
    let bits = u128::from_str_radix(field?, 16).ok()?;
    Some(IpAddr::V6(Ipv6Addr::from_bits(bits)))
}

fn routes_v6(table: &str, found: &mut Vec<Network>) {
    let route = |line: &str| {
        let fields: Vec<&str> = line.split_whitespace().collect();
        let router = u128::from_str_radix(fields.get(4)?, 16).ok()?;
        if hex(fields.get(8))? & VIA_ROUTER_OR_REJECTED != 0 || router != 0 {
            return None;
        }
        let at = v6_field(fields.first())?;
        let bits = u8::from_str_radix(fields.get(1)?, 16).ok()?;
        (bits <= 128 && bits >= FACTS.limits.widest_link_v6).then_some(Network { at, bits })
    };
    found.extend(table.lines().filter_map(route));
}

fn own_v6(table: &str, found: &mut Vec<Network>) {
    found.extend(table.lines().filter_map(|line| {
        let at = v6_field(line.split_whitespace().next().as_ref())?;
        Some(Network { at, bits: 128 })
    }));
}

/// Whether a request may go to a port and to what its host resolved to. One address that is not
/// public is enough to refuse the name.
pub fn check(port: u16, addresses: &[IpAddr], networks: &Path) -> Result<(), Refusal> {
    check_port(port)?;
    if addresses.is_empty() {
        return Err(Refusal::Unresolved);
    }
    if !addresses.iter().copied().all(is_public) {
        return Err(Refusal::NotPublic);
    }
    let own = OwnNetworks::read(networks)?;
    if addresses.iter().any(|address| own.hold(*address)) {
        return Err(Refusal::OwnNetwork);
    }
    Ok(())
}

pub fn check_port(port: u16) -> Result<(), Refusal> {
    if matches!(port, 80 | 443) {
        Ok(())
    } else {
        Err(Refusal::Port)
    }
}
