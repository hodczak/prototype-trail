from __future__ import annotations

import asyncio
import logging
import os
from functools import cached_property
from typing import TYPE_CHECKING

from trail.jupyter.server import Servers
from trail.session import Session

if TYPE_CHECKING:
    from trail.jupyter.jupyter import Jupyter

logger = logging.getLogger(__name__)


class JupyterSession(Session):
    """
    Discovers Jupyter servers and listens to their event feeds while Trail records.

    A session lasts from `start` to `close` or `stop`. See `Session`.
    """

    # Jupyter instance that owns the session
    _parent: Jupyter
    # seconds between server discovery refreshes
    interval = 2.0
    # discovery task of the current run, or None
    task: asyncio.Task[None] | None = None

    @cached_property
    def servers(self) -> Servers:
        """The Jupyter servers found or added during the session."""
        out = Servers(self)
        return out

    @property
    def is_active(self) -> bool:
        """Whether the session is discovering servers."""
        is_active = (
            bool(self)
            and self.task is not None
            and not self.task.done()
        )
        return is_active

    def start(self) -> bool:
        # ai: review docstring
        """
        Start discovery if there is a running loop and Trail's lock is available.

        Returns:
            Whether the session is active after the call.
        """
        if self.is_active:
            return True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug('Not looking for Jupyter servers: no asyncio loop is running')
            return False
        if not self._trail.lock.acquire(self):
            return False
        self.pid = os.getpid()
        self.is_started = True
        logger.info(
            'Looking for Jupyter servers in %s every %g s',
            self._parent.runtime_files.directory,
            self.interval,
        )
        try:
            self.task = loop.create_task(self.run(), name='jupyter-discovery')
            self.servers.refresh()
        except BaseException:
            self.close()
            raise
        return True

    async def run(self) -> None:
        """Refresh server discovery at each interval until the session stops."""
        try:
            while True:
                await asyncio.sleep(self.interval)
                self.servers.refresh()
        except Exception:
            # nothing awaits the task, so raising would only make asyncio report it again
            logger.exception('The search for Jupyter servers failed')
        finally:
            if self.task is asyncio.current_task():
                self.close()

    def close(self) -> None:
        """End the run without waiting."""
        if not self:
            return
        self.is_started = False
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if (
            self.task is not None
            and self.task is not current
            and not self.task.done()
            and not self.task.get_loop().is_closed()
        ):
            self.task.cancel()
        try:
            for server in self.servers.values():
                server.close('stopped')
        finally:
            self._trail.lock.release(self)
            logger.info('Stopped looking for Jupyter servers')

    async def stop(self) -> None:
        """End the run and wait for its tasks."""
        if not self:
            return
        tasks = [
            server.task
            for server in self.servers.values()
            if server.task is not None
            and server.task.get_loop() is asyncio.get_running_loop()
        ]
        if (
            self.task is not None
            and self.task.get_loop() is asyncio.get_running_loop()
        ):
            tasks.append(self.task)
        self.close()
        await asyncio.gather(*tasks, return_exceptions=True)
