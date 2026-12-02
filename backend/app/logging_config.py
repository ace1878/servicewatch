from collections.abc import Iterator
from contextlib import contextmanager
import logging
from time import gmtime


@contextmanager
def application_logging(level: str) -> Iterator[logging.Logger]:
    """Apply ServiceWatch logging for one application lifetime."""
    logger = logging.getLogger("servicewatch")
    previous_handlers = logger.handlers[:]
    previous_level = logger.level
    previous_propagate = logger.propagate
    previous_disabled = logger.disabled

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    formatter.converter = gmtime
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)

    try:
        logger.setLevel(level)
        logger.propagate = False
        logger.disabled = False
        for previous in previous_handlers:
            logger.removeHandler(previous)
        logger.addHandler(handler)
        yield logger
    finally:
        logger.removeHandler(handler)
        handler.close()
        for previous in previous_handlers:
            logger.addHandler(previous)
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate
        logger.disabled = previous_disabled
