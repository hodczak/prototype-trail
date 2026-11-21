from __future__ import annotations

import asyncio
import json
import logging
import ssl
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit, urlunsplit

import psutil
from jupyter_core.paths import jupyter_runtime_dir
from tornado.httpclient import HTTPClientError, HTTPRequest
from tornado.websocket import websocket_connect

from trail import fmt, log
from trail.details import Detailed
from trail.jupyter.message import (
    PREFIX,
    DeliveryHistory,
    Message,
    MessageParseError,
    MessagePayloadValidationError,
    MessageQueue,
    SkipReason,
)
from trail.jupyter.notebook import ContentsServiceV1Event

if TYPE_CHECKING:
    from tornado.websocket import WebSocketClientConnection

    from trail.asset import Asset
    from trail.jupyter.session import JupyterSession

logger = logging.getLogger(__name__)

# connection state of a server's event feed
State = Literal[
    # found but not subscribed, often because the server is not eligible
    'available',
    # opening the feed connection
    'connecting',
    # connected and receiving messages
    'subscribed',
    # connection failed or closed, waiting to reconnect
    'retrying',
    # server rejected the token, a redirect or TLS verification failed
    'refused',
    # server has no event feed
    'unsupported',
    # an unexpected error ended the subscription
    'error',
    # closed by `Jupyter.disconnect`
    'disconnected',
    # runtime file or process is gone, or the session ended
    'stopped',
]


def normalize_url(url: str) -> str:
    # ai: review docstring
    """
    Return the URL that identifies a server, with a slash at the end of its path.

    The path is part of the identity because a JupyterHub runs several servers on one host.
    The slash makes `http://host/base` and `http://host/base/` the same server, and lets API
    paths be appended to the URL.

    Raises:
        ValueError:
            `url` is not an HTTP(S) URL with a host, or has credentials, a query or a fragment.
    """
    parts = urlsplit(url)
    if (
        parts.scheme not in ('http', 'https')
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError('Use an HTTP(S) server URL without credentials, query or fragment')
    out = urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip('/') + '/', '', ''))
    return out


class Secret:
    """A token for authenticating requests. It is hidden in reprs and cannot be pickled."""

    __slots__ = ('value',)

    def __init__(self, value: str) -> None:
        # token text, or empty if the server needs none
        self.value = value

    def __repr__(self) -> str:
        """Display a placeholder that hides the token."""
        return '<secret>'

    def __reduce__(self) -> None:
        """Raise TypeError to prevent the token from being pickled."""
        raise TypeError('Tokens cannot be pickled')


@dataclass(frozen=True, slots=True, kw_only=True)
class ServerInfo:
    """Connection details of a Jupyter server, from its runtime file or `Jupyter.connect`."""

    # normalized base URL of the server
    url: str
    # absolute folder the server serves files from
    root: Path
    # token for authenticating requests
    token: Secret = field(repr=False, compare=False)
    # runtime file the details came from, or None if they came from `Jupyter.connect`
    path: Path | None = None
    # process id of the server, from the runtime file
    pid: int | None = None
    # modification time of the runtime file, in seconds since the epoch
    mtime: float = 0.0
    # whether the server is protected by a password
    is_password_protected: bool = False

    def __post_init__(self) -> None:
        # ai: review docstring
        """
        Normalize the URL and resolve the server root.

        Raises:
            ValueError:
                `url` is not a valid HTTP(S) server URL.
        """
        object.__setattr__(self, 'url', normalize_url(self.url))
        root = (
            Path(self.root)
            .expanduser()
            .resolve()
        )
        object.__setattr__(self, 'root', root)

    @property
    def is_running(self) -> bool:
        # ai: review docstring
        """
        Whether the server process is alive.

        Always True for a server added with `Jupyter.connect`. Trail does not know its process
        ID, since the server can be in a container or on another machine. False if:

        - the runtime file is gone or has no valid PID
        - the process has exited, is a zombie or cannot be inspected
        - the PID was reused by a process started after the runtime file was written
        """
        if self.path is None:
            return True
        if (
            self.pid is None
            or self.pid <= 0
            or not self.path.exists()
        ):
            return False
        try:
            process = psutil.Process(self.pid)
            is_running = (
                process.is_running()
                and process.status() != psutil.STATUS_ZOMBIE
                and process.create_time() <= self.mtime + 1
            )
        except psutil.Error:
            return False
        return is_running


class RuntimeFiles(Mapping[Path, ServerInfo]):
    """The runtime files of the Jupyter servers on this machine, by path."""

    def __init__(self, directory: Path | None = None) -> None:
        """Use the given directory or Jupyter's default runtime directory."""
        if directory is None:
            directory = Path(jupyter_runtime_dir())
        # folder that holds the runtime files
        self.directory = directory
        # details read from each runtime file, by path
        self.data: dict[Path, ServerInfo] = {}
        # modification time in nanoseconds and size in bytes of each file read
        self._file_signatures: dict[Path, tuple[int, int]] = {}

    def __getitem__(self, key: Path) -> ServerInfo:
        """Look up a runtime file by its path."""
        out = self.data[key]
        return out

    def __iter__(self) -> Iterator[Path]:
        """Iterate over runtime file paths."""
        out = iter(sorted(self.data))
        return out

    def __len__(self) -> int:
        """Count the runtime files."""
        out = len(self.data)
        return out

    def refresh(self) -> None:
        """Refresh changed runtime files and remove entries for missing files."""
        paths = set(self.directory.glob('jpserver-*.json'))
        for path in self._file_signatures.keys() - paths:
            del self._file_signatures[path]
            self.data.pop(path, None)
        for path in paths:
            try:
                stat = path.stat()
                signature = (stat.st_mtime_ns, stat.st_size)
                if self._file_signatures.get(path) == signature:
                    continue
                self.data.pop(path, None)
                self._file_signatures.pop(path, None)
                text = path.read_text(encoding='utf-8')
                self._file_signatures[path] = signature
                data = json.loads(text)
                if (
                    not isinstance(data, dict)
                    or data.get('sock')
                ):
                    # todo: decide whether jupyter server websockets are worth supporting?
                    #   Currently unimplemented because it might double the code length for an unlikeley use case?
                    logger.debug('Skipped %s: not an object, or served on a Unix socket', path)
                    continue
                root = data['root_dir']
                token = data.get('token', '')
                pid = data.get('pid')
                if (
                    not isinstance(root, str)
                    or not Path(root).is_absolute()
                    or not isinstance(token, str)
                    or type(pid) is not int
                ):
                    logger.warning('Skipped %s: root_dir, token or pid is not valid', path)
                    continue
                self.data[path] = ServerInfo(
                    path=path,
                    url=data['url'],
                    root=Path(root),
                    token=Secret(token),
                    pid=pid,
                    mtime=stat.st_mtime,
                    is_password_protected=bool(data.get('password', False)),
                )
            except OSError as error:
                logger.debug('Could not read %s: %s', path, error)
                self._file_signatures.pop(path, None)
                self.data.pop(path, None)
            except (ValueError, KeyError, TypeError) as error:
                # exception text can contain the token
                logger.warning('Skipped %s: %s', path, type(error).__name__)
                continue

    def __repr__(self) -> str:
        """List runtime files with their server URLs and roots."""
        lines = [f'{type(self).__name__} ({len(self)})']
        lines.extend(
            f'    {path}: {info.url} {info.root}'
            for path, info in self.items()
        )
        out = '\n'.join(lines)
        return out


@dataclass(slots=True)
class Counts:
    """Message counts of one server's feed."""

    # messages received
    received: int = 0
    # messages recorded as events
    recorded: int = 0
    # skipped messages, by reason
    skipped: Counter[SkipReason] = field(default_factory=Counter)
    # messages with schemas Trail does not handle, by schema id
    unhandled_schema: Counter[str] = field(default_factory=Counter)


@dataclass(eq=False, kw_only=True, repr=False)
class Server(Detailed):
    """One Jupyter server and the state of its event feed subscription."""

    # session that found the server
    session: JupyterSession = field(repr=False)
    # number that `Servers` gives the server, starting at 1. Notices show it
    number: int
    # connection details the server was found with
    info: ServerInfo
    # connection state of the feed
    state: State = 'available'
    # reason for the latest state, or None
    last_error: str | None = None
    # message counts of the feed
    counts: Counts = field(default_factory=Counts)
    # latest messages from the feed
    messages: MessageQueue = field(default_factory=MessageQueue, repr=False)
    # latest deliveries recorded from the feed
    deliveries: DeliveryHistory = field(default_factory=DeliveryHistory, repr=False)
    # asset of each open map copy, by feed subject. A subject is that copy's client ID
    subject2asset: dict[str, Asset] = field(default_factory=dict, repr=False)
    # task that runs subscribe, or None
    task: asyncio.Task[None] | None = field(default=None, repr=False)
    # open feed connection, or None
    socket: WebSocketClientConnection | None = field(default=None, repr=False)
    # wait before the first reconnect
    reconnect_backoff_secs: float = 0.5
    # longest wait between reconnects
    reconnect_ceiling_secs: float = 30.0

    @property
    def is_running(self) -> bool:
        """Whether the server process is alive. See `ServerInfo.is_running`."""
        out = self.info.is_running
        return out

    def headers(self) -> dict[str, str]:
        """Return request headers with authorization when a token is available."""
        if self.info.token.value:
            out = {'Authorization': f'token {self.info.token.value}'}
            return out
        return {}

    @property
    def event_feed_websocket_url(self) -> str:
        # ai: review docstring
        """The websocket URL of the event feed."""
        parts = urlsplit(self.info.url)
        if parts.scheme == 'https':
            scheme = 'wss'
        else:
            scheme = 'ws'
        out = urlunsplit((scheme, parts.netloc, parts.path + 'api/events/subscribe', '', ''))
        return out

    def local_path(self, document_path: str) -> Path | None:
        # ai: review docstring
        """
        Return the absolute path of a file that the server names relative to its root.

        Returns:
            None if the path could lead outside the root. That is an absolute path, or one that
            contains `..`, a backslash, a colon or a NUL character. Otherwise the resolved path.
            Symlinks are followed even if they lead outside the root.
        """
        path = PurePosixPath(document_path)
        if (
            path.is_absolute()
            or '..' in path.parts
            or '\\' in document_path
            or ':' in document_path
            or '\x00' in document_path
        ):
            return None
        out = (self.info.root / Path(*path.parts)).resolve()
        return out

    def handle_message_json(
            self,
            text: str,
            *,
            at: float | None = None,
    ) -> Message | None:
        # ai: review docstring
        """
        Record one message from the feed as an event, or skip it, and count what happened.

        Keeps the message in `messages` and passes it to `Jupyter.on_message`, unless it is about
        a file outside the project or untracked contents. A contents service save is counted as
        recorded when its run closes.

        Args:
            text:
                JSON text of the message.
            at:
                Arrival time in seconds since the epoch. None means now.

        Returns:
            The message, or None if it cannot be parsed or Trail does not handle its schema.
        """
        self.counts.received += 1
        try:
            message = Message.from_text(self, text, number=self.counts.received, at=at)
        except MessageParseError as error:
            self.counts.skipped[SkipReason.INVALID_MESSAGE] += 1
            logger.warning(
                'Skipped message #%d from server #%d: %s',
                self.counts.received,
                self.number,
                error,
            )
            return None
        if (
            not message.schema.startswith(PREFIX)
            and message.schema != ContentsServiceV1Event.schema
        ):
            if message.schema not in self.counts.unhandled_schema:
                logger.debug('Ignoring messages from server #%d with %s', self.number, message.schema)
            self.counts.unhandled_schema[message.schema] += 1
            return None
        try:
            event = message.record()
        except MessagePayloadValidationError as error:
            event = None
            message.skip_reason = SkipReason.INVALID_PAYLOAD
            logger.warning('Could not read a message with %s: %s', message.schema, error)
        if event is not None:
            self.counts.recorded += 1
        if message.skip_reason is not None:
            self.counts.skipped[message.skip_reason] += 1
            logger.debug(
                'Skipped message #%d from server #%d: %s',
                message.number,
                self.number,
                message.skip_reason,
            )
        if message.skip_reason not in (
            SkipReason.OUTSIDE_PROJECT,
            SkipReason.OUTSIDE_ROOT,
            SkipReason.UNSAVED,
            SkipReason.UNTRACKED_CONTENTS,
        ):
            self.messages.append(message)
            self.session._parent.message(message)
        return message

    def fail(
            self,
            state: State,
            reason: str | None = None,
    ) -> None:
        # ai: review docstring
        """
        Set the state and reason, and send a notice.

        Does nothing if neither changes.
        """
        if (
            state == self.state
            and reason == self.last_error
        ):
            return
        logger.debug('Server #%d: %s -> %s %s', self.number, self.state, state, reason)
        self.state = state
        self.last_error = reason
        notice = f'jupyter: #{self.number} {state}'
        if reason is not None:
            notice = f'{notice} {reason}'
        self.session._parent.notice(notice)

    def close(
            self,
            state: State = 'disconnected',
            reason: str | None = None,
    ) -> None:
        """
        Close the feed and set the state, which says why it closed.

        - `disconnected`: the user called `Jupyter.disconnect`.
        - `stopped`: the server or the session ended, or the server's details changed.
        - `available`: the server serves no file that Trail tracks, or the user called
          `Jupyter.connect` again and the feed is about to reopen.
        """
        if self.socket is not None:
            self.socket.close()
            self.socket = None
        if (
            self.task is not None
            and not self.task.done()
            and not self.task.get_loop().is_closed()
        ):
            self.task.cancel()
        self.fail(state, reason)

    async def subscribe(self) -> None:
        """Record feed messages as events and retry when the connection drops."""
        session = self.session
        delay = self.reconnect_backoff_secs
        while (
            session.is_active
            and self.is_running
        ):
            self.fail('connecting')
            socket = None
            try:
                request = HTTPRequest(
                    self.event_feed_websocket_url,
                    headers=self.headers(),
                    follow_redirects=False,
                    connect_timeout=10,
                )
                socket = await websocket_connect(
                    request,
                    ping_interval=20,
                    ping_timeout=20,
                    max_message_size=64 * 1024 * 1024,
                )
                self.socket = socket
                self.fail('subscribed')
                delay = self.reconnect_backoff_secs
                while True:
                    text = await socket.read_message()
                    if text is None:
                        # connection has closed
                        break
                    try:
                        self.handle_message_json(text)
                    except Exception as error:  # noqa: BLE001
                        self.counts.skipped[SkipReason.RECORD_ERROR] += 1
                        # exception text can contain payloads or credentials from a callback.
                        session._parent.notice(f'jupyter: #{self.number} {type(error).__name__}')
                        logger.error(
                            'Could not record a message from server #%d: %s',
                            self.number,
                            log.stack(error),
                        )
            except asyncio.CancelledError:
                raise
            except HTTPClientError as error:
                if error.code in (401, 403):
                    self.fail('refused', f'HTTP {error.code}')
                    return
                if error.code == 404:
                    self.fail('unsupported', 'HTTP 404')
                    return
                if 300 <= error.code < 400:
                    self.fail('refused', 'redirect refused')
                    return
                self.fail('retrying', f'HTTP {error.code}')
            except ssl.SSLError as error:
                logger.debug('Server #%d: %s', self.number, error)
                self.fail('refused', 'TLS verification failed')
                return
            except (OSError, TimeoutError) as error:
                logger.debug('Server #%d: %r', self.number, error)
                self.fail('retrying', 'connection failed')
            except Exception as error:  # noqa: BLE001
                logger.error('Stopped listening to server #%d: %s', self.number, log.stack(error))
                self.fail('error', type(error).__name__)
                return
            finally:
                if socket is not None:
                    socket.close()
                if self.socket is socket:
                    self.socket = None
            if not self.is_running:
                break
            self.fail('retrying', 'connection closed')
            logger.debug('Server #%d: connecting again in %g s', self.number, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, self.reconnect_ceiling_secs)
        self.fail('stopped')

    def details(self) -> Iterator[tuple[str, object]]:
        """Report server status and counts without exposing the token."""
        yield 'number', self.number
        yield 'state', self.state
        yield 'url', self.info.url
        yield 'root', self.info.root
        yield 'counts', self.counts
        if self.last_error is not None:
            yield 'last_error', self.last_error
class Servers(Mapping[str, Server]):
    """The Jupyter servers of one session, by normalized URL."""

    def __init__(self, session: JupyterSession) -> None:
        """Keep the servers discovered or added during one session."""
        # session that owns the servers
        self.session = session
        # each server, by normalized URL
        self.data: dict[str, Server] = {}
        # number given to the latest server
        self.number = 0

    def __getitem__(self, url: str) -> Server:
        # ai: review docstring
        """
        Find the server whose normalized URL matches `url`.

        Raises:
            KeyError:
                No server has this URL.
            ValueError:
                `url` is not a valid HTTP(S) server URL.
        """
        out = self.data[normalize_url(url)]
        return out

    def __iter__(self) -> Iterator[str]:
        """Iterate over normalized server URLs."""
        out = iter(self.data)
        return out

    def __len__(self) -> int:
        """Count the known servers."""
        out = len(self.data)
        return out

    def refresh(self) -> None:
        """Refresh server discovery and subscribe to eligible feeds."""
        def freshness(info: ServerInfo) -> tuple[bool, float]:
            """Order running servers and newer files last."""
            out = (info.is_running, info.mtime)
            return out

        jupyter = self.session._parent
        jupyter.runtime_files.refresh()
        found = {
            info.url: info
            for info in sorted(jupyter.runtime_files.values(), key=freshness)
        }
        found.update(jupyter.manual)
        for url, server in self.data.items():
            if url not in found:
                server.close('stopped')
        for url, info in found.items():
            server = self.data.get(url)
            changed = (
                server is not None
                and (
                    server.info != info
                    or server.info.token.value != info.token.value
                )
            )
            if (
                server is None
                or changed
            ):
                if server is not None:
                    server.close('stopped')
                self.number += 1
                server = Server(session=self.session, number=self.number, info=info)
                self.data[url] = server
                logger.info('Found Jupyter server #%d at %s for %s', self.number, url, info.root)
            if url in jupyter.disconnected:
                server.close()
            elif not server.is_running:
                server.close('stopped')
            elif (
                info.is_password_protected
                and not info.token.value
            ):
                server.fail('available', 'A token is required for password-protected servers')
            elif (
                url not in jupyter.manual
                and not jupyter.overlaps(info.root)
            ):
                server.close('available', 'outside this project')
            elif (
                self.session.is_active
                and server.state in ('available', 'stopped')
            ):
                server.fail('connecting')
                coroutine = server.subscribe()
                server.task = asyncio.create_task(coroutine, name=f'jupyter-{server.number}')

    def __repr__(self) -> str:
        """Show the known servers and their connection states."""
        out = fmt.items(type(self).__name__, self.values())
        return out
