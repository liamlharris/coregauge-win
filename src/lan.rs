//! This PC's address on the local network, for the pairing link.
//!
//! The address the PC reaches the internet from is the right one until a VPN
//! takes that route over: then it is the VPN's, which a phone at home can't
//! reach. So the network adapters get a say too.

use std::net::{IpAddr, Ipv4Addr, SocketAddrV4, UdpSocket};
use windows::Win32::NetworkManagement::IpHelper::{
    GetAdaptersAddresses, GetIfEntry2, GAA_FLAG_INCLUDE_GATEWAYS, GAA_FLAG_SKIP_ANYCAST,
    GAA_FLAG_SKIP_DNS_SERVER, GAA_FLAG_SKIP_MULTICAST, IF_TYPE_ETHERNET_CSMACD,
    IF_TYPE_IEEE80211, IP_ADAPTER_ADDRESSES_LH, MIB_IF_ROW2,
};
use windows::Win32::NetworkManagement::Ndis::IfOperStatusUp;
use windows::Win32::Networking::WinSock::{AF_INET, SOCKADDR_IN, SOCKET_ADDRESS};

/// An IPv4 address on an Ethernet or Wi-Fi adapter that is up. Some VPNs
/// pose as Ethernet, but then not as hardware.
#[derive(Debug, Clone, Copy, PartialEq)]
struct Adapter {
    ip: Ipv4Addr,
    hardware: bool,
    gateway: bool,
    /// Lower is preferred by Windows, such as a cable over Wi-Fi.
    metric: u32,
}

/// Empty when offline.
pub fn lan_ip() -> String {
    pick(&adapters(), route_ip())
        .map(|ip| ip.to_string())
        .unwrap_or_default()
}

/// `route` is the address the PC reaches the internet from. It stays unless it
/// isn't a network card's and an adapter that looks like the LAN has another.
fn pick(adapters: &[Adapter], route: Option<Ipv4Addr>) -> Option<Ipv4Addr> {
    let on_route = adapters.iter().find(|a| Some(a.ip) == route);
    if on_route.is_some_and(|a| a.hardware) {
        return route;
    }
    adapters
        .iter()
        .filter(|a| Some(a.ip) != route)
        // Without a gateway it may be a cable to a NAS. Settle for that only
        // when the route is surely not the LAN's: a VPN tunnel, or none.
        .filter(|a| a.gateway || (a.hardware && on_route.is_none()))
        .min_by_key(|a| (!a.gateway, !a.hardware, a.metric))
        .map(|a| a.ip)
        .or(route)
}

/// "Connects" a UDP socket to a public address: Windows picks the route
/// without sending anything.
fn route_ip() -> Option<Ipv4Addr> {
    let s = UdpSocket::bind("0.0.0.0:0").ok()?;
    s.connect(SocketAddrV4::new(Ipv4Addr::new(8, 8, 8, 8), 80)).ok()?;
    match s.local_addr().ok()?.ip() {
        IpAddr::V4(ip) => Some(ip),
        IpAddr::V6(_) => None,
    }
}

/// Empty when Windows won't say.
fn adapters() -> Vec<Adapter> {
    let flags = GAA_FLAG_INCLUDE_GATEWAYS
        | GAA_FLAG_SKIP_ANYCAST
        | GAA_FLAG_SKIP_MULTICAST
        | GAA_FLAG_SKIP_DNS_SERVER;
    let mut size = 16 * 1024u32;
    let mut out = Vec::new();
    for _ in 0..3 {
        // u64 for the alignment the structs in it need.
        let mut buf = vec![0u64; (size as usize).div_ceil(8)];
        let first = buf.as_mut_ptr().cast::<IP_ADAPTER_ADDRESSES_LH>();
        // SAFETY: `first` points to `size` writable bytes.
        let rc = unsafe { GetAdaptersAddresses(AF_INET.0 as u32, flags, None, Some(first), &mut size) };
        match rc {
            0 => {
                // SAFETY: on success Windows filled `buf` with a linked list
                // that lives as long as `buf`.
                unsafe { read_adapters(first, &mut out) };
                break;
            }
            111 => {} // ERROR_BUFFER_OVERFLOW: `size` now says how much it needs
            _ => break,
        }
    }
    out
}

/// SAFETY: `next` must be a list from GetAdaptersAddresses that is still alive.
unsafe fn read_adapters(mut next: *const IP_ADAPTER_ADDRESSES_LH, out: &mut Vec<Adapter>) {
    while let Some(a) = unsafe { next.as_ref() } {
        next = a.Next;
        if a.OperStatus != IfOperStatusUp
            || !matches!(a.IfType, IF_TYPE_ETHERNET_CSMACD | IF_TYPE_IEEE80211)
        {
            continue;
        }
        let mut row = MIB_IF_ROW2 { InterfaceLuid: a.Luid, ..Default::default() };
        // Bit 0 of the flags is HardwareInterface.
        let hardware = unsafe { GetIfEntry2(&mut row) }.is_ok()
            && row.InterfaceAndOperStatusFlags._bitfield & 1 != 0;
        let mut unicast = a.FirstUnicastAddress;
        while let Some(u) = unsafe { unicast.as_ref() } {
            unicast = u.Next;
            if let Some(ip) = unsafe { ipv4(&u.Address) } {
                if !ip.is_loopback() && !ip.is_link_local() {
                    out.push(Adapter {
                        ip,
                        hardware,
                        gateway: !a.FirstGatewayAddress.is_null(),
                        metric: a.Ipv4Metric,
                    });
                }
            }
        }
    }
}

/// SAFETY: `a` must point to a socket address or to nothing.
unsafe fn ipv4(a: &SOCKET_ADDRESS) -> Option<Ipv4Addr> {
    let sa = unsafe { a.lpSockaddr.as_ref() }?;
    if sa.sa_family != AF_INET {
        return None;
    }
    let sin = unsafe { &*a.lpSockaddr.cast::<SOCKADDR_IN>() };
    // SAFETY: every bit pattern of the union is a valid u32.
    Some(Ipv4Addr::from(unsafe { sin.sin_addr.S_un.S_addr }.to_ne_bytes()))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ip(s: &str) -> Ipv4Addr {
        s.parse().unwrap()
    }

    fn adapter(addr: &str, hardware: bool, gateway: bool, metric: u32) -> Adapter {
        Adapter { ip: ip(addr), hardware, gateway, metric }
    }

    #[track_caller]
    fn check(adapters: &[Adapter], route: &str, want: &str) {
        let route = (!route.is_empty()).then(|| ip(route));
        let want = (!want.is_empty()).then(|| ip(want));
        assert_eq!(pick(adapters, route), want);
    }

    #[test]
    fn no_vpn_keeps_the_internet_address() {
        let cable = adapter("192.168.1.10", true, true, 25);
        let wifi = adapter("192.168.1.11", true, true, 35);
        let vmware = adapter("192.168.56.1", false, false, 35);
        check(&[vmware, wifi, cable], "192.168.1.10", "192.168.1.10");
        check(&[vmware, wifi, cable], "192.168.1.11", "192.168.1.11");
    }

    #[test]
    fn vpn_tunnel_gives_way_to_the_lan() {
        // WireGuard and the like are no Ethernet adapters, so not in the list.
        let cable = adapter("10.0.0.20", true, true, 25);
        let wifi = adapter("10.0.0.21", true, true, 35);
        let vmware = adapter("192.168.56.1", false, false, 5);
        check(&[vmware, wifi, cable], "10.8.0.2", "10.0.0.20");
    }

    #[test]
    fn vpn_posing_as_ethernet_gives_way_to_the_lan() {
        let wifi = adapter("192.168.1.11", true, true, 35);
        let vpn = adapter("10.8.0.6", false, true, 1);
        check(&[vpn, wifi], "10.8.0.6", "192.168.1.11");
    }

    #[test]
    fn vpn_that_took_the_gateway_away() {
        let cable = adapter("192.168.1.10", true, false, 25);
        let vmware = adapter("192.168.56.1", false, false, 5);
        check(&[vmware, cable], "10.8.0.2", "192.168.1.10");
    }

    #[test]
    fn network_card_shared_with_virtual_machines() {
        // Hyper-V moves the card's address to a virtual adapter.
        let switch = adapter("192.168.1.10", false, true, 25);
        let to_nas = adapter("192.168.50.1", true, false, 5);
        check(&[to_nas, switch], "192.168.1.10", "192.168.1.10");
        check(&[to_nas, switch], "10.8.0.2", "192.168.1.10");
    }

    #[test]
    fn nothing_better_than_the_internet_address() {
        check(&[], "10.8.0.2", "10.8.0.2");
        check(&[adapter("192.168.56.1", false, false, 5)], "10.8.0.2", "10.8.0.2");
        check(&[], "", "");
    }

    #[test]
    fn this_pc() {
        let ip = lan_ip();
        assert!(ip.is_empty() || ip.parse::<Ipv4Addr>().is_ok(), "{ip}");
        if let Some(route) = route_ip() {
            assert!(!adapters().is_empty(), "online from {route}, but no adapter found");
        }
    }
}
