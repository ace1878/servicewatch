from datetime import UTC, datetime

from backend.app.models import MAX_URL_BYTES


def validate_url(url: str) -> None:
    """Storage policy only. Callers are responsible for approving the destination."""
    if not isinstance(url, str) or not url.strip() or "\x00" in url:
        raise ValueError("Expected a nonblank URL without NUL characters.")
    try:
        size = len(url.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValueError("URL must be UTF-8 encodable.") from None
    if size > MAX_URL_BYTES:
        raise ValueError(f"URL exceeds {MAX_URL_BYTES} UTF-8 bytes.")


def validate_page(limit: int, offset: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
        raise ValueError("Expected an integer limit from 1 to 100 and a nonnegative integer offset.")


def as_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Expected a timezone-aware datetime.")
    return value.astimezone(UTC)


def validate_period(start: datetime | None, end: datetime | None) -> None:
    lower = as_utc(start) if start is not None else None
    upper = as_utc(end) if end is not None else None
    if lower is not None and upper is not None and lower >= upper:
        raise ValueError("Period start must precede end.")
