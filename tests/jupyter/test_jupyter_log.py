from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

from trail import Trail
from trail.jupyter import kernels as kernels_module
from trail.jupyter.kernels import _Kernel
from trail.jupyter.message import Message
from trail.jupyter.server import RuntimeFiles, Server

from .conftest import map_event_json, receive_and_record, wait_until

TOKEN = 'secret-token'


def write_runtime_file(directory: Path, **fields: object) -> Path:
    """Write the runtime file of a server with `TOKEN` and `fields`. Returns its path."""
    data = dict(
        url='http://localhost:8888/',
        root_dir=str(directory),
        token=TOKEN,
        pid=1,
    )
    data.update(fields)
    out = directory / 'jpserver-1.json'
    out.write_text(json.dumps(data), encoding='utf-8')
    return out


@pytest.mark.parametrize(
    'fields',
    [
        {'root_dir': 'relative'},
        {'pid': 'one'},
        {'url': f'http://localhost:8888/?token={TOKEN}'},
    ],
)
def test_an_invalid_runtime_file_is_reported_once_without_its_token(
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        fields: dict[str, object],
) -> None:
    path = write_runtime_file(tmp_path, **fields)
    runtime_files = RuntimeFiles(tmp_path)
    runtime_files.refresh()
    runtime_files.refresh()
    assert len(runtime_files) == 0
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert str(path) in record.getMessage()
    assert TOKEN not in caplog.text


def test_a_failing_message_callback_is_logged_without_the_text_of_its_exception(
        trail: Trail,
        server: Server,
        caplog: pytest.LogCaptureFixture,
) -> None:
    def raise_payload(message: Message) -> None:
        """Fail with an exception that quotes the message."""
        raise RuntimeError(str(message.data))

    trail.jupyter.on_message = raise_payload
    receive_and_record(server, map_event_json(verb='private-verb'))
    assert server.counts.recorded == 1
    [record] = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR
    ]
    assert record.name == 'trail.jupyter.jupyter'
    assert 'raise_payload' in record.getMessage()
    assert 'private-verb' not in caplog.text


def test_skipped_messages_are_logged_with_the_reason(
        server: Server,
        caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, 'trail.jupyter')
    server.handle_message_json('not json')
    server.handle_message_json(map_event_json(path=None))
    assert 'Skipped message #1 from server #1: Expected JSON text' in caplog.messages
    assert 'Skipped message #2 from server #1: unsaved' in caplog.messages


def test_an_ignored_schema_is_logged_once(
        server: Server,
        caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, 'trail.jupyter')
    text = json.dumps(dict(schema_id='https://events.jupyter.org/other'))
    server.handle_message_json(text)
    server.handle_message_json(text)
    ignored = [
        message
        for message in caplog.messages
        if 'https://events.jupyter.org/other' in message
    ]
    assert len(ignored) == 1


def test_a_failed_search_for_servers_is_logged(
        trail: Trail,
        caplog: pytest.LogCaptureFixture,
) -> None:
    session = trail.jupyter.session
    session.interval = 0

    async def run() -> None:
        assert session.start()

        def raise_error() -> None:
            """Stand in for `Servers.refresh` and fail."""
            raise RuntimeError('the search broke')

        session.servers.refresh = raise_error
        await asyncio.wait([session.task])

    asyncio.run(run())
    [record] = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR
    ]
    assert record.name == 'trail.jupyter.session'
    assert str(record.exc_info[1]) == 'the search broke'
    assert not session


@pytest.mark.parametrize(
    ('error', 'level'),
    [
        (ConnectionRefusedError('refused'), logging.DEBUG),
        (RuntimeError('private code'), logging.ERROR),
    ],
)
def test_a_kernel_failure_is_an_error_unless_the_kernel_is_unreachable(
        server: Server,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        error: Exception,
        level: int,
) -> None:
    caplog.set_level(logging.DEBUG, 'trail.jupyter.kernels')

    def kernel_records() -> list[logging.LogRecord]:
        """The records logged about kernels so far."""
        out = [
            record
            for record in caplog.records
            if record.name == 'trail.jupyter.kernels'
        ]
        return out

    async def raise_error(*args: object, **kwargs: object) -> None:
        """Stand in for `websocket_connect` and fail."""
        raise error

    monkeypatch.setattr(kernels_module, 'websocket_connect', raise_error)

    async def run() -> None:
        kernels = server.session.kernels
        kernel = _Kernel(server=server, id='kernel-1')
        kernels.data[(server.info.url, kernel.id)] = kernel
        kernels._connect(kernel)
        await wait_until(lambda: bool(kernel_records()))
        kernels.close()

    asyncio.run(run())
    first = kernel_records()[0]
    assert first.levelno == level
    assert 'kernel-1' in first.getMessage()
    assert 'private code' not in caplog.text
