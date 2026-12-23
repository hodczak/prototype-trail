from __future__ import annotations

import logging
import os
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from logging.handlers import MemoryHandler
from typing import Final, TextIO

from tornado.log import LogFormatter

# environment variable that sets the level when the command line does not
VARIABLE: Final = 'TRAIL_LOG_LEVEL'
LEVELS: Final = ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')
# layout of Jupyter's own log, e.g. [I 14:02:11 trail.watchdog] Stopped watching
FORMAT: Final = '%(color)s[%(levelname)1.1s %(asctime)s %(name)s]%(end_color)s %(message)s'

# parent of the logger that each module gets with logging.getLogger(__name__)
logger = logging.getLogger('trail')


class StderrHandler(logging.StreamHandler):
    # ai: review docstring
    """
    Writes records to the current `sys.stderr`.

    The console replaces `sys.stderr` while it runs, to print above its command bar.
    """

    def __init__(self) -> None:
        """Skip the parent's constructor, which would keep one stream."""
        logging.Handler.__init__(self)

    @property
    def stream(self) -> TextIO:
        """The current `sys.stderr`."""
        return sys.stderr


# the only handler Trail adds, and only from its command line
handler = StderrHandler()


def configure(
        level: str | None = None,
        default: str = 'INFO',
) -> None:
    # ai: review docstring
    """
    Write Trail's log to the terminal.

    Only the `trail` command calls this. A script or a notebook that imports Trail configures
    logging itself, e.g. with `logging.basicConfig`. Calling this again only changes the level.

    Args:
        level:
            The lowest level to write. If None, it is read from `TRAIL_LOG_LEVEL`.
        default:
            The level to use if `TRAIL_LOG_LEVEL` is not set or is not a level.
    """
    if level is None:
        level = os.environ.get(VARIABLE, default)
    requested = level
    level = level.upper()
    is_known = level in LEVELS
    if not is_known:
        level = default
    formatter = LogFormatter(fmt=FORMAT, datefmt='%H:%M:%S')
    handler.setFormatter(formatter)
    # adding the same handler twice has no effect
    logger.addHandler(handler)
    logger.setLevel(level)
    if not is_known:
        logger.warning('%r is not a log level; using %s', requested, level)


@contextmanager
def held() -> Iterator[None]:
    # ai: review docstring
    """
    Hold the records logged in the context and write them when it ends.

    A record written during a full-screen view would interrupt it. Does nothing if `configure`
    was not called.
    """
    if handler not in logger.handlers:
        yield
        return
    memory = MemoryHandler(
        capacity=10_000,
        flushLevel=logging.CRITICAL + 1,
        target=handler,
    )
    logger.removeHandler(handler)
    logger.addHandler(memory)
    try:
        yield
    finally:
        logger.removeHandler(memory)
        logger.addHandler(handler)
        # writes the records it holds
        memory.close()


def stack(error: BaseException) -> str:
    # ai: review docstring
    """
    Return the class of an exception and the calls that led to it.

    The exception's message is left out. Use this where the message can hold a payload or a
    token.
    """
    frames = traceback.format_tb(error.__traceback__)
    out = ''.join((f'{type(error).__name__}\n', *frames))
    out = out.rstrip()
    return out
