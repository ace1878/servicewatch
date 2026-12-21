"""Single-attempt connection boundary. No socket, resolver or TLS implementation."""

import asyncio
import math
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Literal, Protocol

from ..security.destination import Destination
from ..security.ip_policy import require_public
from ..security.url_policy import IPAddress, TargetURL, parse_target
from .contracts import TransportFailure
from .engine import current_check_deadline


class PeerVerificationError(Exception):
    """The actual remote endpoint could not be confirmed. Do not send data."""


class Connection(Protocol):
    def peer_address(self) -> tuple[str, int]:
        """Read the actual remote IP and port. Reject nonzero IPv6 scope IDs."""
        ...

    def close(self) -> None:
        """Release ownership immediately, without blocking or awaiting shutdown."""
        ...


class Connector(Protocol):
    async def connect(self, address: IPAddress, port: int, *, deadline: float) -> Connection:
        """Dial this numeric endpoint once, without DNS, proxy, TLS or payload.
        Own all resources until return. Clean up and propagate cancellation on exit.
        """
        ...


@dataclass(frozen=True, slots=True, repr=False)
class TLSIdentity:
    """Mandatory chain and reference identity checks for the TLS adapter."""

    reference: str | IPAddress
    verify_certificate: Literal[True] = field(default=True, init=False)

    @property
    def sni(self) -> str | None:
        return self.reference if isinstance(self.reference, str) else None


@dataclass(frozen=True, slots=True, repr=False)
class PinnedConnection:
    connection: Connection
    target: TargetURL
    address: IPAddress

    @property
    def tls(self) -> TLSIdentity | None:
        return TLSIdentity(self.target.host) if self.target.scheme == "https" else None


def _validate_pin(destination: Destination, address: IPAddress) -> TargetURL:
    # Trust the caller for fresh approval, but reject inconsistent snapshots.
    if type(destination) is not Destination or type(destination.target) is not TargetURL:
        raise ValueError("Invalid destination.")
    target, addresses = destination.target, destination.addresses
    host = target.host
    if (type(host) not in (str, IPv4Address, IPv6Address) or type(target.scheme) is not str
            or type(target.path) is not str or type(target.port) is not int):
        raise ValueError("Invalid target.")
    authority = f"[{host}]" if isinstance(host, IPv6Address) else str(host)
    if (target.scheme, target.port) not in (("http", 80), ("https", 443)):
        authority += f":{target.port}"
    if parse_target(f"{target.scheme}://{authority}{target.path}") != target:
        raise ValueError("Inconsistent target.")

    if type(address) not in (IPv4Address, IPv6Address) or type(addresses) is not tuple:
        raise ValueError("Invalid pin.")
    for candidate in addresses:
        if type(candidate) not in (IPv4Address, IPv6Address):
            raise ValueError("Invalid destination address.")
        require_public(candidate)
    if (address not in addresses or len(set(addresses)) != len(addresses)
            or (not isinstance(host, str) and addresses != (host,))):
        raise ValueError("Pin does not match destination.")
    return target


def verify_peer(connection: Connection, address: IPAddress, port: int) -> None:
    try:
        peer = connection.peer_address()
        if (type(peer) is tuple and len(peer) == 2 and type(peer[0]) is str
                and len(peer[0]) <= 45 and type(peer[1]) is int and peer[1] == port):
            actual = ip_address(peer[0])
            require_public(actual)  # Reject mapped and scoped IPv6 before comparison.
            if actual == address and callable(getattr(connection, "close", None)):
                return
    except Exception:
        # Peer metadata and adapter diagnostics may contain sensitive information.
        pass
    raise PeerVerificationError("Could not verify connected peer.")


def connection_deadline(deadline: float | None) -> float:
    active = current_check_deadline()
    if deadline is None:
        deadline = active
    if type(deadline) is not float or not math.isfinite(deadline):
        raise ValueError("Expected a finite absolute loop deadline.")
    if active is not None:
        deadline = min(active, deadline)
    return deadline


def close_on_error(connection: Connection, error: BaseException) -> None:
    try:
        connection.close()
    except (Exception, asyncio.CancelledError):
        error.add_note("Connection cleanup failed.")


async def open_pinned(
    destination: Destination, address: IPAddress, *, connector: Connector, deadline: float | None = None,
) -> PinnedConnection:
    """Borrow the check's loop.time() deadline or require one outside check_http.
    On success the caller must close the returned connection in a finally block.
    """
    target = _validate_pin(destination, address)
    deadline = connection_deadline(deadline)
    loop = asyncio.get_running_loop()
    if loop.time() >= deadline:
        raise TransportFailure("timeout")

    task = asyncio.current_task()
    cancellations = task.cancelling()
    connection = None
    timeout = asyncio.timeout_at(deadline)

    def check_handoff() -> None:
        # timeout_at removes its own cancellation request on exit.
        if task.cancelling() > cancellations:
            raise asyncio.CancelledError
        if timeout.expired() or loop.time() >= deadline:
            raise TransportFailure("timeout")

    try:
        async with timeout:
            connection = await connector.connect(address, target.port, deadline=deadline)
            # Deliver pending cancellation while this function still owns the handle.
            await asyncio.sleep(0)
        check_handoff()
        verify_peer(connection, address, target.port)
        check_handoff()
        return PinnedConnection(connection, target, address)
    except BaseException as error:
        if connection is not None:
            close_on_error(connection, error)
        if isinstance(error, TimeoutError) and timeout.expired():
            raise TransportFailure("timeout") from error
        raise
