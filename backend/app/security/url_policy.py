import re
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address
from urllib.parse import unquote_to_bytes


MAX_URL_BYTES = 2048
IPAddress = IPv4Address | IPv6Address
Origin = tuple[str, str, int]
_AUTHORITY = re.compile(r"(\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+)(?::([1-9][0-9]{0,4}))?")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PATH = re.compile(r"(?:[a-zA-Z0-9/._~!$&'()*+,;=:@-]|[^\x00-\x7f]|%[0-9a-fA-F]{2})*")


class InvalidURL(ValueError):
    """The supplied text is outside the accepted URL grammar."""


@dataclass(frozen=True, slots=True, repr=False)
class TargetURL:
    scheme: str
    host: str | IPAddress
    port: int
    path: str

    @property
    def origin(self) -> Origin:
        return self.scheme, str(self.host), self.port


def _host(value: str) -> str | IPAddress:
    if value.startswith("["):
        return IPv6Address(value[1:-1])
    labels = value.split(".")
    if len(value) > 253 or len(labels) < 2:
        raise InvalidURL
    if any(not _LABEL.fullmatch(label) or label.startswith("xn--") for label in labels):
        raise InvalidURL
    # A numeric final label can trigger legacy IPv4 parsing. Never retry it as DNS.
    if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", labels[-1]):
        return IPv4Address(value)
    return value


def _validate_path(path: str) -> None:
    if path.startswith("//") or not _PATH.fullmatch(path):
        raise InvalidURL
    # Only unreserved ASCII and UTF-8 text may be escaped. Keep the original path.
    for escape in re.findall(r"%([0-9a-fA-F]{2})", path):
        char = chr(int(escape, 16))
        if char.isascii() and not (char.isalnum() or char in "-._~"):
            raise InvalidURL
    decoded = unquote_to_bytes(path).decode("utf-8")
    if not decoded.isprintable() or any(c.isspace() for c in decoded):
        raise InvalidURL


def parse_target(raw: str) -> TargetURL:
    """Validate syntax only. Do not infer permission or resolve the host here."""
    try:
        if type(raw) is not str or len(raw) > MAX_URL_BYTES or len(raw.encode()) > MAX_URL_BYTES:
            raise InvalidURL
        if not raw.isprintable() or any(c.isspace() or c in "\\?#" for c in raw):
            raise InvalidURL
        scheme, separator, rest = raw.partition("://")
        if not separator or not scheme.isascii() or scheme.lower() not in ("http", "https"):
            raise InvalidURL
        scheme = scheme.lower()
        authority, _, tail = rest.partition("/")
        match = _AUTHORITY.fullmatch(authority)
        if not match:
            raise InvalidURL
        host = _host(match[1].lower())
        port = int(match[2]) if match[2] else (443 if scheme == "https" else 80)
        if port > 65535:
            raise InvalidURL
        path = "/" + tail
        _validate_path(path)
        return TargetURL(scheme, host, port, path)
    except ValueError:
        # ipaddress and Unicode errors can retain the input in exception arguments.
        pass
    raise InvalidURL("Invalid target URL.")
