from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from trail import log
from trail.jupyter.page import DocumentEvent, ModeEvent, PageEvent
from trail.jupyter.server import RuntimeFiles, Secret, ServerInfo, normalize_url
from trail.jupyter.session import JupyterSession
from trail.node import Node

if TYPE_CHECKING:
    from trail.event import Events
    from trail.jupyter.message import Message
    from trail.trail import Trail

logger = logging.getLogger(__name__)


class Jupyter(Node):
    # ai: review docstring
    """
    Discovery of Jupyter servers and configuration of the session that listens to them.
    """

    # called with status text, such as a server's state change
    on_notice: Callable[[str], None] | None = None
    # called with each message a server emits, except those about files outside the project
    on_message: Callable[[Message], None] | None = None

    def __init__(self, parent: Trail) -> None:
        """Create the session owned by this instance."""
        super().__init__(parent)
        # runtime files of the servers on this machine
        self.runtime_files = RuntimeFiles()
        # servers added with `connect`, by URL
        self.manual: dict[str, ServerInfo] = {}
        # URLs passed to `disconnect`. Trail ignores these servers until `connect` is called
        self.disconnected: set[str] = set()
        # session that listens to the servers
        self._session = JupyterSession(self)

    @property
    def session(self) -> JupyterSession:
        """The current session, whether or not it has started."""
        return self._session

    @session.deleter
    def session(self) -> None:
        """Close the current session and replace it with a fresh one."""
        self._session.close()
        self._session = JupyterSession(self)

    def connect(
            self,
            *,
            url: str,
            token: str,
            root: str | Path,
    ) -> None:
        # ai: review docstring
        """
        Add a server that Trail cannot find itself, such as one in a container.

        Args:
            url:
                Server's base URL, including any base path.
            token:
                Server's authentication token. Pass an empty string if no token is needed.
            root:
                Server's document root as seen by Trail. Trail resolves relative document paths
                against it.

        Raises:
            ValueError:
                `url` is not an HTTP(S) URL, or has credentials, a query or a fragment.
        """
        info = ServerInfo(url=url, token=Secret(token), root=Path(root))
        self.manual[info.url] = info
        self.disconnected.discard(info.url)
        server = self.session.servers.data.get(info.url)
        if server is not None:
            server.close('available')
        self.session.servers.refresh()

    def disconnect(self, url: str) -> None:
        # ai: review docstring
        """
        Stop listening to a server.

        Raises:
            ValueError:
                `url` is not a valid HTTP(S) server URL.
        """
        url = normalize_url(url)
        self.disconnected.add(url)
        server = self.session.servers.data.get(url)
        if server is not None:
            server.close()

    def overlaps(self, root: Path) -> bool:
        """Whether a server rooted at `root` can serve a file that Trail tracks."""
        out = any(
            root == project_dir.path
            or project_dir.path.is_relative_to(root)
            or (
                project_dir.is_recursive
                and root.is_relative_to(project_dir.path)
            )
            for project_dir in self._trail.dirs
        )
        if not out:
            out = any(
                asset.path.is_relative_to(root)
                for asset in self._trail.assets
            )
        return out

    def is_inside_project(self, folder: Path) -> bool:
        """Whether files in `folder` belong to the project."""
        out = any(
            folder == project_dir.path
            or (
                project_dir.is_recursive
                and folder.is_relative_to(project_dir.path)
            )
            for project_dir in self._trail.dirs
        )
        return out

    def focus(
            self,
            *,
            server: str,
            frontend_id: str,
    ) -> Events:
        # ai: review docstring
        """
        Return the focus and tool events of one browser page, in the order the page sent them.

        Args:
            server:
                Base URL of the server that reported the events.
            frontend_id:
                ID of the browser page.

        Returns:
            Events without a sequence number come last, ordered by time.

        Raises:
            ValueError:
                `server` is not a valid HTTP(S) server URL.
        """
        url = normalize_url(server)
        events = [
            event
            for event in self._trail.events
            if (
                (
                    isinstance(event, ModeEvent)
                    or (
                        isinstance(event, DocumentEvent)
                        and event.is_focus
                    )
                )
                and event.server == url
                and event.frontend_id == frontend_id
            )
        ]

        def order(event: PageEvent) -> tuple[bool, int, object]:
            sequence = event.focus_seq
            if type(sequence) is int:
                out = (False, sequence, event.timestamp)
            else:
                out = (True, 0, event.timestamp)
            return out

        # page order can differ from arrival order across document streams
        events.sort(key=order)
        keys = [
            event.id
            for event in events
        ]
        out = self._trail.events.select.subset(keys)
        return out

    def notice(self, text: str) -> None:
        """Pass status text to `self.on_notice`. A failing callback is logged."""
        if self.on_notice is not None:
            try:
                self.on_notice(text)
            except Exception as error:  # noqa: BLE001
                logger.error('The on_notice callback failed: %s', log.stack(error))

    def message(self, message: Message) -> None:
        """Pass a message to `self.on_message`. A failing callback is logged."""
        if self.on_message is not None:
            try:
                self.on_message(message)
            except Exception as error:  # noqa: BLE001
                logger.error('The on_message callback failed: %s', log.stack(error))

    def __repr__(self) -> str:
        """Show the servers known to the current session."""
        out = repr(self.session.servers)
        return out
