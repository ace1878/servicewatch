from ipaddress import IPv4Address, IPv4Network, IPv6Network

from .url_policy import IPAddress


# Also exclude special assignments that can be classified as globally reachable.
_SPECIAL_V4 = tuple(map(IPv4Network, (
    "192.0.0.0/24", "192.31.196.0/24", "192.52.193.0/24", "192.88.99.0/24",
    "192.175.48.0/24", "168.63.129.16/32",
)))
_ISATAP_MARKERS = (bytes.fromhex("00005efe"), bytes.fromhex("02005efe"))
_GLOBAL_V6 = IPv6Network("2000::/3")  # Excludes both standard NAT64 prefixes.
_SPECIAL_V6 = tuple(map(IPv6Network, (
    "2001::/23", "2002::/16", "2620:4f:8000::/48", "3ffe::/16", "3fff::/20",
)))


class ForbiddenAddress(ValueError):
    """A numeric destination was denied by the address policy."""


def require_public(address: IPAddress) -> None:
    if (not address.is_global or address.is_private or address.is_loopback
            or address.is_link_local or address.is_unspecified
            or address.is_multicast or address.is_reserved):
        raise ForbiddenAddress
    if isinstance(address, IPv4Address):
        if any(address in subnet for subnet in _SPECIAL_V4):
            raise ForbiddenAddress
        return

    if (address.scope_id is not None or address.ipv4_mapped is not None
            or address.is_site_local or address not in _GLOBAL_V6
            or any(address in subnet for subnet in _SPECIAL_V6)
            or address.packed[8:12] in _ISATAP_MARKERS):
        raise ForbiddenAddress
