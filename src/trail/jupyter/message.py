from __future__ import annotations

import json
import logging
from collections import OrderedDict, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from trail import fmt, log
from trail.asset import Asset
from trail.details import Detailed
from trail.jupyter.event import JupyterEvent

if TYPE_CHECKING:
    from trail.jupyter.server import Server

PREFIX = 'https://schema.jupytergis.org/events/'

logger = logging.getLogger(__name__)


class SkipReason(StrEnum):
    """Why a message on the event feed was skipped."""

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
    # recording raised an error
    RECORD_ERROR = 'record error'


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
            at: float | None = None,
    ) -> Message | None:
        """
        Parse one feed message and count it on the server. Return None if the text is not a
        JSON object with a schema id, or if the schema is not a JupyterGIS one.
        """
        server.counts.received += 1
        try:
            payload = json.loads(text)
            if not isinstance(payload, dict):
                raise TypeError
            schema = payload.pop('schema_id')
            if not isinstance(schema, str):
                raise TypeError
        except (ValueError, TypeError, KeyError):
            server.counts.skipped[SkipReason.INVALID_MESSAGE] += 1
            logger.warning(
                'Skipped message #%d from server #%d: %s',
                server.counts.received,
                server.number,
                SkipReason.INVALID_MESSAGE,
            )
            return None
        if not schema.startswith(PREFIX):
            if schema not in server.counts.unhandled_schema:
                logger.debug('Ignoring messages from server #%d with %s', server.number, schema)
            server.counts.unhandled_schema[schema] += 1
            return None
        if at is None:
            timestamp = datetime.now(UTC)
        else:
            timestamp = datetime.fromtimestamp(at, UTC)
        out = cls(
            number=server.counts.received,
            timestamp=timestamp,
            server=server,
            schema=schema,
            data=payload,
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

    def record(self) -> None:
        """
        Record the message as an event, or skip it with a reason. Counts a skip on the server.
        Keeps the message in `server.messages` unless it is unsaved or outside the server root
        or the project. Passes a kept message to `Jupyter.on_message`.
        """
        server = self.server
        try:
            self._record()
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            self.skip_reason = SkipReason.INVALID_PAYLOAD
            logger.warning('Could not read a message with %s: %s', self.schema, log.stack(error))
        if self.skip_reason is not None:
            server.counts.skipped[self.skip_reason] += 1
            logger.debug(
                'Skipped message #%d from server #%d: %s',
                self.number,
                server.number,
                self.skip_reason,
            )
        if self.skip_reason in (
                SkipReason.OUTSIDE_PROJECT,
                SkipReason.OUTSIDE_ROOT,
                SkipReason.UNSAVED,
        ):
            return
        server.messages.append(self)
        server.session._parent.message(self)

    def _record(self) -> None:
        """
        Find the map file and its tracked asset, then record the event. Writes the file to
        `path` and the asset to `asset`. Skips the message if the file cannot be used or
        the delivery was already recorded.
        """
        server = self.server
        session = server.session
        jupyter = session._parent
        trail = session._trail
        data = self.data
        if (
                not isinstance(data.get('verb'), str)
                or not isinstance(data.get('object'), dict)
        ):
            raise TypeError('Expected a verb and object')
        document_path = data['object']['document_path']
        if (
                document_path is not None
                and not isinstance(document_path, str)
        ):
            raise ValueError('Expected a document path or null')
        subject = data.get('subject')
        if (
                'subject' in data
                and not isinstance(subject, str)
        ):
            raise ValueError('Expected a subject string')

        # an unsaved map belongs to no project, even if the server root is the home directory
        if (
                not document_path
                or PurePosixPath(document_path).name == 'unsaved_project'
        ):
            self.skip_reason = SkipReason.UNSAVED
            return
        path = server.locate(document_path)
        if path is None:
            self.skip_reason = SkipReason.OUTSIDE_ROOT
            return
        self.path = path
        asset = server.subject2asset.get(subject)
        # todo: replace subject links when room IDs are available
        if (
                asset is not None
                and trail.assets.id2entry.get(asset.id) is not asset
        ):
            self.skip_reason = SkipReason.OFFTRAILED
            return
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
            self.skip_reason = SkipReason.OFFTRAILED
            return
        if (
                asset is None
                and not jupyter.is_inside_project(path.parent)
        ):
            self.skip_reason = SkipReason.OUTSIDE_PROJECT
            return
        if not path.is_file():
            self.skip_reason = SkipReason.FILE_MISSING
            return
        if asset is None:
            trail.assets.scan(path)
            asset = trail.assets.get(path)
        if asset is not None:
            self.path = asset.path
            if subject:
                server.subject2asset[subject] = asset
        self.asset = asset

        # only stream identity identifies a retried delivery across views
        stream = data.get('stream')
        seq = data.get('seq')
        delivery = None
        if (
                isinstance(stream, str)
                and stream
                and type(seq) is int
                and seq >= 0
        ):
            delivery = (stream, seq)
            if delivery in server.deliveries:
                self.skip_reason = SkipReason.DUPLICATE_DELIVERY
                return
        event_cls = JupyterEvent.registry.get(self.schema)
        fields = dict(
            data=data,
            server=server.info.url,
            path=str(self.path),
            timestamp=self.timestamp,
        )
        if event_cls is None:
            event = JupyterEvent(schema=self.schema, **fields)
        else:
            event = event_cls(**fields)
        event.entry = asset
        # todo: add burst and save handling for non-focus events separately
        event.apply(trail)
        self.event = event
        server.counts.recorded += 1
        if delivery is not None:
            server.deliveries.add(delivery)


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
