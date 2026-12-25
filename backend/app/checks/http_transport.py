"""One HTTP/1.1 GET over a freshly approved pin. Never reuse the stream."""

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from ipaddress import IPv6Address
from urllib.parse import quote

from ..security.destination import Destination
from ..security.url_policy import IPAddress
from .adapters import _check_time
from .connection import _validate_pin, connection_deadline
from .contracts import MAX_HEAD, ResponseHead, TransportFailure, validate_header_budget
from .streams import ApplicationStream, open_stream


MAX_STATUS_LINE = 4096
MAX_FIELD_LINE = 8192
MAX_FIELDS = 100
MAX_INFORMATIONAL = 5

_STATUS = re.compile(rb"HTTP/1\.[01] ([1-5][0-9]{2}) [\t\x20-\x7e\x80-\xff]*")
_FIELD = re.compile(rb"([!#$%&'*+.^_\x60|~0-9A-Za-z-]+):([\t\x20-\x7e\x80-\xff]*)")


@dataclass(frozen=True, slots=True)
class HTTPHead(ResponseHead):
    """Final fields in wire order. header_bytes includes all interim heads."""

    headers: tuple[tuple[bytes, bytes], ...] = field(repr=False)


class HTTPProtocolError(TransportFailure):
    """Missing or unusable response head within the existing failure taxonomy."""

    def __init__(self) -> None:
        super().__init__("connection_error")


def _request(destination: Destination, address: IPAddress) -> bytes:
    target = _validate_pin(destination, address)
    host = target.host
    authority = f"[{host}]" if isinstance(host, IPv6Address) else str(host)
    if (target.scheme, target.port) not in (("http", 80), ("https", 443)):
        authority += f":{target.port}"
    # The URL policy already checked escapes and excludes queries and fragments.
    path = quote(target.path, safe="/%!$&'()*+,;=:@")
    return (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {authority}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")


async def _read_head(stream: ApplicationStream, budget: int) -> HTTPHead:
    data = bytearray()
    cursor = 0

    async def line(limit: int) -> bytes:
        # Never rescan a fragmented prefix. Count CRLF against both limits.
        nonlocal cursor
        scan = cursor
        end = min(cursor + limit, budget)
        while True:
            lf = data.find(b"\n", scan, end)
            if lf >= 0:
                if lf == cursor or data[lf - 1] != 13:
                    raise HTTPProtocolError
                value = bytes(data[cursor:lf - 1])
                cursor = lf + 1
                return value
            if len(data) >= end:
                raise TransportFailure("header_limit", status)
            scan = len(data)
            chunk = await stream.read(min(4096, end - scan))
            if not chunk:
                raise HTTPProtocolError
            data.extend(chunk)

    count = interim = 0
    while True:
        status = None
        match = _STATUS.fullmatch(await line(MAX_STATUS_LINE))
        if not match:
            raise HTTPProtocolError
        status = int(match[1])
        if status == 101:
            raise HTTPProtocolError
        if status < 200:
            interim += 1
            if interim > MAX_INFORMATIONAL:
                raise TransportFailure("header_limit", status)

        headers = []
        while raw := await line(MAX_FIELD_LINE):
            count += 1
            if count > MAX_FIELDS:
                raise TransportFailure("header_limit", status)
            match = _FIELD.fullmatch(raw)
            if not match:
                raise HTTPProtocolError
            headers.append((match[1], match[2].strip(b" \t")))
        if status >= 200:
            # No framing decisions. Discard any coalesced body bytes.
            return HTTPHead(status, cursor, tuple(headers))


@asynccontextmanager
async def _response_head(
    destination: Destination, address: IPAddress, *, deadline: float, max_header_bytes: int,
) -> AsyncIterator[HTTPHead]:
    """The caller owns the timeout scope. Yield at validation, before closing."""
    validate_header_budget(max_header_bytes)
    request = _request(destination, address)
    _check_time(deadline)
    stream = await open_stream(destination, address, deadline=deadline)
    try:
        _check_time(deadline)
        await stream.write_all(request)
        head = await _read_head(stream, max_header_bytes)
        _check_time(deadline)
        yield head
    except BaseException as error:
        try:
            stream.close()
        except (Exception, asyncio.CancelledError):
            error.add_note("Stream cleanup failed.")
        raise
    stream.close()


async def get_response_head(
    destination: Destination, address: IPAddress, *,
    deadline: float | None = None, max_header_bytes: int = MAX_HEAD,
) -> HTTPHead:
    """Own and close one stream. The caller supplies fresh approval and a single pin."""
    deadline = connection_deadline(deadline)
    try:
        async with asyncio.timeout_at(deadline):
            async with _response_head(
                destination, address, deadline=deadline, max_header_bytes=max_header_bytes,
            ) as head:
                result = head
    except TimeoutError:
        failure = TransportFailure("timeout")
    else:
        _check_time(deadline)
        return result
    raise failure
