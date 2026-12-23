//! Which addresses are public ones.
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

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
    pub at: IpAddr,
    pub bits: u8,
}

impl Network {
    pub fn holds(&self, address: IpAddr) -> bool {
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
pub fn translated(address: Ipv6Addr) -> Option<Ipv4Addr> {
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
