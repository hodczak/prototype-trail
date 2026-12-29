from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from trail import Trail, log
from trail.cli import main, parse


@pytest.fixture(autouse=True)
def restore_trail_logger() -> Iterator[None]:
    """Remove the terminal handler and the level that a test gives the `trail` logger."""
    level = log.logger.level
    yield
    log.logger.removeHandler(log.handler)
    log.logger.setLevel(level)


def test_records_go_to_the_current_stderr(
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    log.configure('INFO')
    # the console replaces sys.stderr after the handler was added
    replaced = io.StringIO()
    monkeypatch.setattr('sys.stderr', replaced)
    logging.getLogger('trail.watchdog').info('Placed %d watches', 2)
    assert capsys.readouterr().err == ''
    assert replaced.getvalue().endswith(' trail.watchdog] Placed 2 watches\n')


def test_configuring_again_changes_the_level_and_keeps_one_handler(
        capsys: pytest.CaptureFixture[str],
) -> None:
    log.configure('DEBUG')
    log.configure('WARNING')
    log.logger.info('hidden')
    log.logger.warning('shown')
    written = capsys.readouterr().err
    assert 'hidden' not in written
    assert written.count('shown') == 1


def test_the_environment_sets_the_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(log.VARIABLE, 'debug')
    log.configure()
    assert log.logger.level == logging.DEBUG
    # the command line wins
    log.configure('ERROR')
    assert log.logger.level == logging.ERROR


def test_an_unknown_level_in_the_environment_is_reported(
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(log.VARIABLE, 'loud')
    log.configure()
    assert log.logger.level == logging.INFO
    assert "'loud' is not a log level; using INFO" in capsys.readouterr().err


def test_held_records_are_written_when_the_context_ends(
        capsys: pytest.CaptureFixture[str],
) -> None:
    log.configure('INFO')
    with log.held():
        log.logger.error('during the full-screen view')
        assert capsys.readouterr().err == ''
    assert capsys.readouterr().err.count('during the full-screen view') == 1
    log.logger.info('after it')
    assert capsys.readouterr().err.count('after it') == 1


def test_holding_does_not_add_the_handler_to_an_unconfigured_log(
        capsys: pytest.CaptureFixture[str],
) -> None:
    with log.held():
        log.logger.info('not written')
    assert log.handler not in log.logger.handlers
    assert capsys.readouterr().err == ''


def test_a_stack_leaves_out_the_message_of_the_exception() -> None:
    token = 'x' * 8
    try:
        raise ValueError(token)
    except ValueError as error:
        out = log.stack(error)
    assert out.startswith('ValueError\n')
    assert 'test_a_stack_leaves_out_the_message_of_the_exception' in out
    assert token not in out


def test_the_command_line_takes_a_level_in_any_case() -> None:
    assert parse(['--log-level', 'debug']).log_level == 'DEBUG'
    assert parse([]).log_level is None
    with pytest.raises(SystemExit):
        parse(['--log-level', 'loud'])


def test_a_listing_is_printed_without_info_records(
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    Trail(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert main(['ontrail']) == 0
    assert capsys.readouterr().err == ''
    monkeypatch.setenv(log.VARIABLE, 'INFO')
    assert main(['ontrail']) == 0
    assert 'Opened Trail' in capsys.readouterr().err


def test_opening_and_watching_a_project_is_logged(
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, 'trail')

    async def run() -> None:
        trail = Trail(tmp_path)
        await trail.watchdog.session.stop()

    asyncio.run(run())
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name in ('trail.trail', 'trail.watchdog')
    ]
    [created, watching, stopped] = messages
    assert created.startswith('Created Trail ')
    assert watching.startswith('Watching ')
    assert stopped == 'Stopped watching'


def test_a_failed_watchdog_consumer_is_logged(
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
) -> None:
    async def run() -> None:
        trail = Trail(tmp_path)
        session = trail.watchdog.session
        session.debounce = 0

        def raise_error() -> bool:
            """Stand in for `consume` and fail."""
            raise RuntimeError('the consumer broke')

        session.consume = raise_error
        session.woken.set()
        with pytest.raises(RuntimeError):
            await session.consumer
        session.close()

    asyncio.run(run())
    [record] = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR
    ]
    assert record.name == 'trail.watchdog'
    assert str(record.exc_info[1]) == 'the consumer broke'
