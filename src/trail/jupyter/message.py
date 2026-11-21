from __future__ import annotations

import json
from collections import OrderedDict, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from trail import fmt
from trail.asset import Asset
from trail.details import Detailed
from trail.jupyter.event import JupyterEvent
from trail.jupyter.notebook import ContentsServiceV1Event

if TYPE_CHECKING:
    from trail.jupyter.server import Server

# schema id prefix of JupyterGIS messages
PREFIX = 'https://schema.jupytergis.org/events/'
# schema id of the message that names the cell of an execute request
NOTEBOOK = f'{PREFIX}notebook/v1'


class SkipReason(StrEnum):
    """Why a message was skipped, or a kernel connection was lost."""

    # message text is not a JSON object with a schema id
    INVALID_MESSAGE = 'invalid message'
    # payload lacks a field or has a field of the wrong type
    INVALID_PAYLOAD = 'invalid payload'
    # map has not been saved to a file
    UNSAVED = 'unsaved'
    # path escapes the server root
    OUTSIDE_ROOT = 'outside root'
    # file is not in a folder the project tracks
    OUTSIDE_PROJECT = 'outside project'
    # file is offtrailed, ignored, Trail metadata or no longer tracked
    OFFTRAILED = 'offtrailed'
    # file does not exist
    FILE_MISSING = 'file missing'
    # message repeats a delivery that was already recorded
    DUPLICATE_DELIVERY = 'duplicate delivery'
    # contents service message is not a save of a tracked file
    UNTRACKED_CONTENTS = 'untracked contents'
    # recording raised an error
    RECORD_ERROR = 'record error'
    # kernel connection failed or dropped
    KERNEL_CONNECTION = 'kernel connection'


class MessageParseError(ValueError):
    """The text of a feed message is not a JSON object with a schema ID."""


class MessagePayloadValidationError(ValueError):
    """The payload of a feed message lacks a field that Trail needs."""


@dataclass(frozen=True, slots=True, kw_only=True)
class MessagePayload:
    """
    The fields of a JupyterGIS message that Trail reads to find its map.

    Jupyter Server checks the type of each field against the event's schema before it sends the
    message. Only missing fields are checked here.
    """

    # path of the map relative to the server root, or None if the map has not been saved
    document_path: str | None
    # client ID of the map copy that sent the message, or None if omitted
    subject: str | None
    # stream and sequence number, which a repeated delivery shares, or None if omitted
    delivery: tuple[str, int] | None

    @classmethod
    def from_data(cls, data: dict[str, Any]) -> MessagePayload:
        # ai: review docstring
        """
        Read the fields from the data of a message.

        Raises:
            MessagePayloadValidationError:
                The verb, the object or the object's document path is missing.
        """
        obj = data.get('object')
        if (
                data.get('verb') is None
                or obj is None
                or 'document_path' not in obj
        ):
            msg = 'Expected a verb and an object with a document path'
            raise MessagePayloadValidationError(msg)
        document_path = obj['document_path']
        subject = data.get('subject')
        stream = data.get('stream')
        seq = data.get('seq')
        delivery = None
        if (
                stream is not None
                and seq is not None
        ):
            delivery = (stream, seq)
        out = cls(document_path=document_path, subject=subject, delivery=delivery)
        return out


@dataclass(kw_only=True, slots=True, repr=False)
class Message(Detailed):
    """One message from a server's event feed, with what became of it."""

    # position among all messages received from the server, starting at 1
    number: int
    # arrival time
    timestamp: datetime
    # server that sent the message
    server: Server = field(repr=False)
    # schema id of the payload
    schema: str
    # the payload without its schema id
    data: dict[str, Any] = field(repr=False)
    # absolute path of the file named by the message, or None if it names no usable file
    path: Path | None = None
    # why it was skipped, or None if it was not
    skip_reason: SkipReason | None = None
    # tracked asset of the map file, or None
    asset: Asset | None = field(default=None, repr=False)
    # event this message became part of, or None if the message was skipped
    event: JupyterEvent | None = None

    @classmethod
    def from_text(
            cls,
            server: Server,
            text: str,
            *,
            number: int,
            at: float | None = None,
    ) -> Message:
        # ai: review docstring
        """
        Parse the text of one feed message.

        Args:
            server:
                Server that sent the message.
            text:
                JSON text of the message.
            number:
                Position among all messages received from the server.
            at:
                Arrival time in seconds since the epoch. None means now.

        Raises:
            MessageParseError:
                The text is not a JSON object with a schema ID.
        """
        try:
            data = json.loads(text)
        except ValueError as error:
            raise MessageParseError('Expected JSON text') from error
        if (
                not isinstance(data, dict)
                or not isinstance(data.get('schema_id'), str)
        ):
            raise MessageParseError('Expected a JSON object with a schema ID')
        schema = data.pop('schema_id')
        if at is None:
            timestamp = datetime.now(UTC)
        else:
            timestamp = datetime.fromtimestamp(at, UTC)
        out = cls(
            number=number,
            timestamp=timestamp,
            server=server,
            schema=schema,
            data=data,
        )
        return out

    def details(self) -> Iterator[tuple[str, object]]:
        """Yield message details without the raw payload."""
        names = (
            'number', 'timestamp', 'server', 'schema', 'path',
            'skip_reason', 'event',
        )
        for name in names:
            value = getattr(self, name)
            if isinstance(value, datetime):
                value = fmt.clock(value)
            elif isinstance(value, JupyterEvent):
                value = value.id
            elif isinstance(value, Path):
                value = str(value)
            elif name == 'server':
                value = self.server.info.url
            if value is not None:
                yield name, value

    def record(self) -> JupyterEvent | None:
        # ai: review docstring
        """
        Handle the message by its schema, or skip it with a reason.

        - A notebook message names the cell of a kernel execution.
        - Any other JupyterGIS message is added to the log as an event.
        - A contents service save joins a run of saves.

        Returns:
            The event added to the log. None if the message is skipped, and `skip_reason` then says
            why. Also None if the message joined a run, which the session logs when the run closes,
            or if it named a cell.

        Raises:
            MessagePayloadValidationError:
                The payload lacks a field.
        """
        if self.schema == NOTEBOOK:
            # the page's request names the cell of a kernel's execution
            self.server.session.kernels.request(self.server, self)
            return None
        if self.schema.startswith(PREFIX):
            event = self._record()
            return event
        self.skip_reason = self._observe()
        return None

    def _record(self) -> JupyterEvent | None:
        # ai: review docstring
        """
        Add a JupyterGIS message to the log as an event.

        Returns:
            The event, or None if the message is skipped. `skip_reason` then says why.

        Raises:
            MessagePayloadValidationError:
                The payload lacks a field.
        """
        payload = MessagePayload.from_data(self.data)
        skip_reason = self._find_asset(payload)
        # only stream identity identifies a retried delivery across views
        if (
                skip_reason is None
                and payload.delivery in self.server.deliveries
        ):
            skip_reason = SkipReason.DUPLICATE_DELIVERY
        if skip_reason is not None:
            self.skip_reason = skip_reason
            return None
        event_cls = JupyterEvent.registry.get(self.schema, JupyterEvent)
        event = event_cls.from_message(self)
        # activation and deactivation are recorded without save confirmation
        # todo: add burst and save handling for non-focus events separately
        event.apply(self.server.session._trail)
        self.event = event
        if payload.delivery is not None:
            self.server.deliveries.add(payload.delivery)
        return event

    def _find_asset(self, payload: MessagePayload) -> SkipReason | None:
        # ai: review docstring
        """
        Find the map file and its tracked asset, and set `path` and `asset`.

        Returns:
            Why the message cannot be recorded, or None if it can.
        """
        trail = self.server.session._trail
        # an unsaved map belongs to no project, even if the server root is the home directory
        if (
                not payload.document_path
                or PurePosixPath(payload.document_path).name == 'unsaved_project'
        ):
            return SkipReason.UNSAVED
        path = self.server.local_path(payload.document_path)
        if path is None:
            return SkipReason.OUTSIDE_ROOT
        self.path = path
        asset = self.server.subject2asset.get(payload.subject)
        # todo: replace subject links when room IDs are available
        if (
                asset is not None
                and trail.assets.id2entry.get(asset.id) is not asset
        ):
            return SkipReason.OFFTRAILED
        if (
                asset is None
                and not path.exists()
        ):
            asset = trail.events.moved_from(path)
        if asset is None:
            asset = trail.assets.get(path)
        else:
            path = asset.path
        if asset is not None:
            self.path = asset.path
        if (
                path in trail.entries.offtrailed
                or trail.entries.is_metadata(path)
                or (
                        asset is None
                        and trail.offtrail.ignores(path)
                )
        ):
            return SkipReason.OFFTRAILED
        if (
                asset is None
                and not trail.jupyter.is_inside_project(path.parent)
        ):
            return SkipReason.OUTSIDE_PROJECT
        if not path.is_file():
            return SkipReason.FILE_MISSING
        if asset is None:
            trail.assets.scan(path)
            asset = trail.assets.get(path)
        if asset is not None:
            self.path = asset.path
            if payload.subject is not None:
                self.server.subject2asset[payload.subject] = asset
        self.asset = asset
        return None

    def _observe(self) -> SkipReason | None:
        # ai: review docstring
        """
        Add a contents service save of a tracked file to its run.

        Returns:
            Why the message is skipped, or None if it joined a run.

        Raises:
            MessagePayloadValidationError:
                The message has no `path`.
        """
        document_path = self.data.get('path')
        if document_path is None:
            raise MessagePayloadValidationError('Expected a contents path')
        path = self.server.local_path(document_path)
        if path is None:
            return SkipReason.OUTSIDE_ROOT
        asset = self.server.session._trail.assets.get(path)
        if (
                self.data.get('action') != 'save'
                or asset is None
        ):
            return SkipReason.UNTRACKED_CONTENTS
        self.path = path
        self._save(asset)
        return None

    def _save(self, asset: Asset) -> None:
        # ai: review docstring
        """
        Add a save to the open run of a tracked file.

        A gap longer than `run_gap` closes the open run and starts a new one.
        """
        session = self.server.session
        at = self.timestamp.timestamp()
        run = session.runs.get(asset.path)
        if (
                run is not None
                and at - run.saves[-1] > session.run_gap
        ):
            session._close_run(asset.path)
            run = None
        if run is None:
            event = ContentsServiceV1Event(
                data=self.data,
                server=self.server.info.url,
                path=str(self.path),
                timestamp=self.timestamp,
                started=self.timestamp,
                saves=0,
            )
            event.entry = asset
            run = _Run(
                event=event,
                server=self.server,
                saves=[],
                messages=[],
            )
            session.runs[asset.path] = run
        run.saves.append(at)
        run.messages.append(self)
        run.event.saves += 1
        run.event.timestamp = self.timestamp
        self.event = run.event


class MessageQueue(deque[Message]):
    """The latest messages from one server's feed, oldest first. Drops the oldest when full."""

    def __init__(
            self,
            messages: Iterable[Message] = (),
            maxlen: int | None = 1000,
    ) -> None:
        """Hold `messages`, and at most `maxlen` in total."""
        super().__init__(messages, maxlen)

    def __repr__(self) -> str:
        """Show each message and what became of it."""
        out = fmt.items(type(self).__name__, self)
        return out


class DeliveryHistory:
    """The latest deliveries recorded from one server's feed, to recognize a repeated one."""

    # most deliveries remembered
    limit = 10000

    def __init__(self) -> None:
        # stream and sequence number of each delivery, oldest first
        self.data: OrderedDict[tuple[str, int], None] = OrderedDict()

    def __contains__(self, delivery: tuple[str, int]) -> bool:
        """Whether a delivery was recorded and is still remembered."""
        is_remembered = delivery in self.data
        return is_remembered

    def add(self, delivery: tuple[str, int]) -> None:
        """Remember a delivery, and forget the oldest beyond the limit."""
        self.data[delivery] = None
        while len(self.data) > self.limit:
            self.data.popitem(last=False)


@dataclass(slots=True, kw_only=True, eq=False)
class _Run:
    # ai: review docstring
    """The saves of one tracked file, logged as one event when the run closes."""

    # the event the run becomes
    event: ContentsServiceV1Event
    # the server that reported the saves
    server: Server
    # epoch seconds of each save
    saves: list[float]
    # the message of each save, skipped if the run is dropped
    messages: list[Message]
