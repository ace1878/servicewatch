from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address
from typing import Protocol

from .ip_policy import require_public
from .url_policy import IPAddress, Origin, TargetURL, parse_target


class UnapprovedOrigin(ValueError):
    """No exact scheme, host and port approval."""


class ResolutionFailed(ValueError):
    """Expected lookup failure or an unusable answer."""


class ResolverFailure(Exception):
    """Resolver signal for NXDOMAIN, SERVFAIL or another expected lookup failure."""


@dataclass(frozen=True, slots=True, repr=False)
class DNSAnswer:
    """Both families required. Empty tuple means NODATA, None means incomplete."""

    a: tuple[str, ...] | None
    aaaa: tuple[str, ...] | None


class Resolver(Protocol):
    async def resolve(self, hostname: str) -> DNSAnswer:
        """Return complete A and AAAA answers for the exact canonical name.
        Raise ResolverFailure or TimeoutError on failure. Clean up on cancellation
        and propagate it. Never return a truncated response as complete.
        """
        ...


@dataclass(frozen=True, slots=True, repr=False)
class Destination:
    target: TargetURL
    addresses: tuple[IPAddress, ...]


async def _resolve(hostname: str, resolver: Resolver) -> DNSAnswer:
    try:
        return await resolver.resolve(hostname)
    except (ResolverFailure, TimeoutError):
        error = ResolutionFailed()
    except Exception:
        error = RuntimeError("Unexpected resolver error.")
    # Do not retain raw resolver exceptions, even via __context__.
    raise error


def _addresses(answer: DNSAnswer) -> tuple[IPAddress, ...]:
    if type(answer) is not DNSAnswer:
        raise ResolutionFailed
    addresses = []
    for family, records in ((IPv4Address, answer.a), (IPv6Address, answer.aaaa)):
        if type(records) is not tuple:
            raise ResolutionFailed
        for record in records:
            if type(record) is not str or len(record) > 45:
                raise ResolutionFailed
            try:
                address = family(record)
            except ValueError:
                address = None
            if address is None:
                raise ResolutionFailed
            require_public(address)
            addresses.append(address)
    if not addresses:
        raise ResolutionFailed
    return tuple(dict.fromkeys(addresses))


async def validate_destination(
    raw: str, *, approved: frozenset[Origin] = frozenset(), resolver: Resolver | None = None,
) -> Destination:
    """Check a trusted caller's exact allowlist before any resolution. Never connect."""
    target = parse_target(raw)
    # Python compares True and 1.0 equal to port 1. Require exact field types.
    if type(approved) is not frozenset or target.origin not in approved:
        raise UnapprovedOrigin
    for entry in approved:
        if type(entry) is not tuple or tuple(map(type, entry)) != (str, str, int):
            raise UnapprovedOrigin
    if isinstance(target.host, str):
        if resolver is None:
            raise ResolutionFailed
        addresses = _addresses(await _resolve(target.host, resolver))
    else:
        require_public(target.host)
        addresses = (target.host,)
    return Destination(target, addresses)
