//! Which addresses are this computer's or on a private network, as `jarvis/addresses.py` has them.

use std::net::IpAddr;

/// Whether it is this computer.
pub fn is_loopback(address: IpAddr) -> bool {
    address.to_canonical().is_loopback()
}

/// Whether it is in Tailscale's range, whose links are encrypted.
pub fn is_tailscale(address: IpAddr) -> bool {
    matches!(address, IpAddr::V4(four) if four.octets()[0] == 100 && four.octets()[1] & 0xc0 == 64)
}

/// Whether it is this computer, or on a network of the owner's own.
pub fn is_private(address: IpAddr) -> bool {
    is_loopback(address)
        || is_tailscale(address)
        || match address {
            IpAddr::V4(four) => four.is_private(),
            IpAddr::V6(six) => six.is_unique_local(),
        }
}
