"""Which addresses count as private, for the two places a key may cross the network unencrypted
if the owner says so: an API grant marked allow_plain_http, and a Vault on the local network."""
from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Iterable

# Where a key may travel unencrypted, if the owner says so: this machine and the private ranges.
# Not link-local (169.254.0.0/16, fe80::/10): that is where a cloud's metadata service answers,
# at 169.254.169.254, and nothing an owner runs an API on.
PRIVATE = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                             "::1/128", "fc00::/7")]


def private(host: str, resolve: Callable[[str], Iterable[str]]) -> bool:
    try:
        addresses = [host] if is_ip(host) else list(resolve(host))
    except OSError:
        return False

    def one(a: str) -> bool:
        if not is_ip(a):
            return False
        ip = ipaddress.ip_address(a)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        return any(ip.version == n.version and ip in n for n in PRIVATE)
    return bool(addresses) and all(one(a) for a in addresses)


def is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def lookup(host: str) -> list[str]:
    return sorted({info[4][0] for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)})
