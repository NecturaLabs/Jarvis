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

const fn v4(a: u8, b: u8, c: u8, d: u8, bits: u8) -> Network {
    Network {
        at: IpAddr::V4(Ipv4Addr::new(a, b, c, d)),
        bits,
    }
}

const fn v6(start: [u16; 4], bits: u8) -> Network {
    let [a, b, c, d] = start;
    Network {
        at: IpAddr::V6(Ipv6Addr::new(a, b, c, d, 0, 0, 0, 0)),
        bits,
    }
}

/// IANA's special-purpose registries and multicast.
const SPECIAL: [Network; 27] = [
    v4(0, 0, 0, 0, 8),
    v4(10, 0, 0, 0, 8),
    v4(100, 64, 0, 0, 10), // carriers' own networks and Tailscale
    v4(127, 0, 0, 0, 8),
    v4(169, 254, 0, 0, 16),
    v4(172, 16, 0, 0, 12),
    v4(192, 0, 0, 0, 24),
    v4(192, 0, 2, 0, 24),
    v4(192, 168, 0, 0, 16),
    v4(198, 18, 0, 0, 15),
    v4(198, 51, 100, 0, 24),
    v4(203, 0, 113, 0, 24),
    v4(224, 0, 0, 0, 4), // multicast
    v4(240, 0, 0, 0, 4),
    v6([0, 0, 0, 0], 96), // ::, ::1 and the deprecated form of IPv4 in IPv6
    v6([0x64, 0xff9b, 1, 0], 48),
    v6([0x100, 0, 0, 0], 64),
    v6([0x100, 0, 0, 1], 64), // the dummy prefix (RFC 9780)
    v6([0x2001, 0, 0, 0], 23),
    v6([0x2001, 0xdb8, 0, 0], 32),
    v6([0x2002, 0, 0, 0], 16), // 6to4
    v6([0x3fff, 0, 0, 0], 20),
    v6([0x5f00, 0, 0, 0], 16), // segment routing (RFC 9602)
    v6([0xfc00, 0, 0, 0], 7),
    v6([0xfe80, 0, 0, 0], 10),
    // Deprecated, and Python calls it global, but a network may still route it as its own.
    v6([0xfec0, 0, 0, 0], 10),
    v6([0xff00, 0, 0, 0], 8), // multicast
];

/// Parts of the above that are public.
const PUBLIC_WITHIN: [Network; 8] = [
    v4(192, 0, 0, 9, 32),
    v4(192, 0, 0, 10, 32),
    Network {
        at: IpAddr::V6(Ipv6Addr::new(0x2001, 1, 0, 0, 0, 0, 0, 1)),
        bits: 128,
    },
    Network {
        at: IpAddr::V6(Ipv6Addr::new(0x2001, 1, 0, 0, 0, 0, 0, 2)),
        bits: 128,
    },
    v6([0x2001, 3, 0, 0], 32),
    v6([0x2001, 4, 0x112, 0], 48),
    v6([0x2001, 0x20, 0, 0], 28),
    v6([0x2001, 0x30, 0, 0], 28),
];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Network {
    at: IpAddr,
    bits: u8,
}

impl Network {
    fn holds(&self, address: IpAddr) -> bool {
        match (self.at, address) {
            (IpAddr::V4(at), IpAddr::V4(address)) => {
                (at.to_bits() ^ address.to_bits()).leading_zeros() >= self.bits.into()
            }
            (IpAddr::V6(at), IpAddr::V6(address)) => {
                (at.to_bits() ^ address.to_bits()).leading_zeros() >= self.bits.into()
            }
            _ => false,
        }
    }
}

/// The IPv4 address an IPv6 one stands for through a translator: NAT64 (`64:ff9b::/96`) and
/// IPv4-translated (`::ffff:0:0:0/96`).
fn translated(address: Ipv6Addr) -> Option<Ipv4Addr> {
    match address.segments() {
        [0x64, 0xff9b, 0, 0, 0, 0, a, b] | [0, 0, 0, 0, 0xffff, 0, a, b] => {
            Some(Ipv4Addr::from_bits(u32::from(a) << 16 | u32::from(b)))
        }
        _ => None,
    }
}

/// Whether an address is a public one. IPv4 carried in IPv6 is judged as that IPv4 address, except
/// in the deprecated form `::10.0.0.1`, which is refused.
pub fn is_public(address: IpAddr) -> bool {
    if let IpAddr::V6(v6) = address
        && let Some(v4) = translated(v6).or_else(|| v6.to_ipv4_mapped())
    {
        return is_public(v4.into());
    }
    !SPECIAL.iter().any(|network| network.holds(address))
        || PUBLIC_WITHIN.iter().any(|network| network.holds(address))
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
