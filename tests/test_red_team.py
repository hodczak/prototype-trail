"""
Bugs that lock a project, lose its records, or let a project from someone else do harm.

Each test failed on the code it was written for. An `xfail` marker says how. The change that fixes
the bug removes the marker. `pytest --runxfail` runs the tests as if they had no markers.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from stat import S_IMODE

import pytest

from trail import Trail
from trail.cli import main
from trail.cli.init import init
from trail.event import DirMovedEvent, Event, FileAccessEvent, WatchdogEvent


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A project folder that tracks `*.csv` and holds the empty file `last.csv`."""
    out = tmp_path / 'project'
    out.mkdir()
    (out / '.ontrail').write_text('./\n*.csv\n', encoding='utf-8')
    (out / 'last.csv').touch()
    return out


async def wait_until(predicate: Callable[[], bool]) -> None:
    """Wait until `predicate()` is true. Raise TimeoutError after 3 seconds."""
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.01)


def record_and_return_events(
        root: Path,
        action: Callable[[], None],
) -> tuple[Trail, list[Event]]:
    """
    Run `action` while Trail records the project. Return the Trail and the events logged for it.

    `last.csv` is deleted after `action`. Trail handles events in order, so it has handled those of
    `action` once that deletion is logged. The deletion is left out of the events returned.
    """
    trail = Trail(root)
    last = trail.assets[root / 'last.csv']
    before = len(trail.events)

    def is_last_deletion(event: Event) -> bool:
        """Whether an event is the deletion of `last.csv`."""
        is_deletion = (
            isinstance(event, WatchdogEvent)
            and event.entry is last
            and event.event_type == 'deleted'
        )
        return is_deletion

    async def run() -> None:
        # the inner timeout cancels the wait, and the outer one a session that does not stop
        async with asyncio.timeout(4):
            async with trail.watchdog.session:
                action()
                last.path.unlink()
                await wait_until(lambda: any(map(is_last_deletion, trail.events)))

    asyncio.run(run())
    events = [
        event
        for event in list(trail.events)[before:]
        if not is_last_deletion(event)
    ]
    return trail, events


class TestLog:
    """A crash, a full disk or an odd file name must not lock the project or lose its records."""

    @pytest.mark.xfail(
        strict=True,
        raises=json.JSONDecodeError,
        reason='the project cannot be opened again',
    )
    def test_a_line_cut_off_by_a_crash_is_skipped(
            self,
            root: Path,
            caplog: pytest.LogCaptureFixture,
    ) -> None:
        trail = Trail(root)
        log = trail.events.jsonl.path
        log.write_bytes(log.read_bytes()[:-20])
        reopened = Trail(root)
        assert f'{log}:{len(trail.events)}' in caplog.text
        kept = trail.events.ids[:-1]
        assert reopened.events.ids[:len(kept)] == kept
        # the record that was cut off tracked last.csv, which is tracked again
        assert root / 'last.csv' in reopened.assets
        assert Trail(root).events.ids == reopened.events.ids

    @pytest.mark.skipif(sys.platform != 'linux', reason='only Linux allows such a name')
    @pytest.mark.xfail(
        strict=True,
        raises=UnicodeEncodeError,
        reason='the project cannot be opened',
    )
    def test_a_file_name_that_is_not_utf8_is_logged(self, root: Path) -> None:
        path = root / os.fsdecode(b'caf\xe9.csv')
        path.touch()
        trail = Trail(root)
        reopened = Trail(root)
        assert reopened.assets[path].id == trail.assets[path].id
        # other tools can still read the log
        trail.events.jsonl.path.read_text(encoding='utf-8')

    @pytest.mark.xfail(strict=True, raises=AssertionError, reason='the log becomes private (0600)')
    def test_rewriting_the_log_keeps_its_permissions(self, root: Path) -> None:
        trail = Trail(root)
        log = trail.events.jsonl.path
        log.chmod(0o664)
        trail.events.clear()
        assert S_IMODE(log.stat().st_mode) == 0o664

    @pytest.mark.xfail(
        strict=True,
        raises=json.JSONDecodeError,
        reason='the project cannot be opened again',
    )
    @pytest.mark.init_record
    def test_an_empty_project_json_is_restored_from_the_log(
            self,
            root: Path,
            caplog: pytest.LogCaptureFixture,
    ) -> None:
        trail = Trail(root)
        path = trail.json.path
        path.write_text('', encoding='utf-8')
        reopened = Trail(root)
        assert str(path) in caplog.text
        assert reopened.id == trail.id
        assert Trail(root).id == trail.id

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason='each open truncates project.json, so a crash or a second process finds it empty',
    )
    def test_opening_a_project_leaves_project_json_alone(self, root: Path) -> None:
        path = Trail(root).json.path
        os.utime(path, (0, 0))
        Trail(root)
        assert path.stat().st_mtime == 0


class TestConsumer:
    """One event that fails must not stop the recording of the others."""

    @pytest.mark.xfail(
        strict=True,
        raises=TimeoutError,
        reason='nothing more is recorded, and the session never stops',
    )
    def test_recording_goes_on_after_a_link_to_itself(self, root: Path) -> None:
        def link_to_itself() -> None:
            """Create the link `loop.csv` with itself as its target."""
            (root / 'loop.csv').symlink_to('loop.csv')

        trail, events = record_and_return_events(root, link_to_itself)
        assert events == []
        assert root / 'last.csv' in trail.assets

    @pytest.mark.xfail(
        strict=True,
        raises=RuntimeError,
        reason='the sessions of the other files are lost',
    )
    def test_a_failing_observer_does_not_lose_other_files_at_the_end(
            self,
            root: Path,
            caplog: pytest.LogCaptureFixture,
    ) -> None:
        first = root / 'first.csv'
        first.touch()
        trail = Trail(root)
        session = trail.watchdog.session

        def fail_for_first_csv(event: FileAccessEvent) -> bool:
            """Raise for `first.csv`, and leave any other session to Trail."""
            if event.src_path == str(first):
                raise RuntimeError('observer failed')
            return False

        trail.watchdog.observers.append(fail_for_first_csv)

        async def run() -> None:
            async with session:
                first.write_text('1\n', encoding='utf-8')
                (root / 'last.csv').write_text('2\n', encoding='utf-8')
                await wait_until(lambda: len(session.folds) == 2)

        asyncio.run(run())
        assert 'observer failed' in caplog.text
        event: FileAccessEvent = trail.events.select[-1]
        assert isinstance(event, FileAccessEvent)
        assert event.src_path == str(root / 'last.csv')


class TestLinks:
    """An event about a symlink is not an event about the file it points to."""

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason='data.csv is logged as created',
    )
    def test_a_new_link_is_not_a_new_file(self, root: Path) -> None:
        (root / 'data.csv').touch()
        _, events = record_and_return_events(
            root,
            lambda: (root / 'latest.csv').symlink_to('data.csv'),
        )
        assert events == []

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason='data.csv is logged as deleted',
    )
    def test_updating_a_link_does_not_delete_its_target(self, root: Path) -> None:
        latest = root / 'latest.csv'
        (root / 'data.csv').touch()
        latest.symlink_to('data.csv')

        def update_link() -> None:
            """Remove `latest.csv` and create it again, as `ln -sf` does."""
            latest.unlink()
            latest.symlink_to('data.csv')

        _, events = record_and_return_events(root, update_link)
        assert events == []

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason='the move is lost, and data.csv is tracked twice',
    )
    def test_a_folder_moved_and_replaced_by_a_link_is_moved(self, root: Path) -> None:
        folder = root / 'data'
        folder.mkdir()
        (folder / 'data.csv').touch()

        def move_and_link() -> None:
            """Move `data` to `archive`, and leave a link at its old path."""
            folder.rename(root / 'archive')
            folder.symlink_to('archive')

        trail, events = record_and_return_events(root, move_and_link)
        assert [
            type(event)
            for event in events
        ] == [DirMovedEvent]
        moved: DirMovedEvent = events[0]
        assert moved.src_path == str(folder)
        assert moved.dest_path == str(root / 'archive')
        assert list(moved.assets) == ['data.csv']
        assert folder / 'data.csv' not in trail.assets.path2entry
        assert root / 'archive' / 'data.csv' in trail.assets.path2entry

    @pytest.mark.xfail(strict=True, raises=AssertionError, reason='nothing is logged')
    def test_a_file_moved_away_and_replaced_by_a_link_is_deleted(
            self,
            root: Path,
            tmp_path: Path,
    ) -> None:
        data = root / 'data.csv'
        data.touch()
        elsewhere = tmp_path / 'data.csv'

        def move_and_link() -> None:
            """Move `data.csv` out of the project, and leave a link at its old path."""
            data.rename(elsewhere)
            data.symlink_to(elsewhere)

        _, events = record_and_return_events(root, move_and_link)
        assert [
            type(event)
            for event in events
        ] == [WatchdogEvent]
        deletion: WatchdogEvent = events[0]
        assert deletion.event_type == 'deleted'
        assert deletion.src_path == str(data)


class TestUntrustedProject:
    """A project from someone else, such as a clone, must not reach outside its folder."""

    @pytest.mark.parametrize('name', ['.trail/lock', '.trail/events.jsonl', '.offtrail.tmp'])
    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason='opening the project overwrites a file outside it',
    )
    def test_a_planted_link_is_not_written_through(
            self,
            root: Path,
            tmp_path: Path,
            name: str,
    ) -> None:
        outside = tmp_path / 'outside.txt'
        outside.touch()
        (root / '.trail').mkdir()
        (root / name).symlink_to(outside)

        async def open_and_record() -> None:
            """Open the project and record it for a moment."""
            async with Trail(root).watchdog.session:
                pass

        # Trail can refuse the link or replace it
        with suppress(OSError):
            asyncio.run(open_and_record())
        assert outside.read_text(encoding='utf-8') == ''

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason='`trail init` creates a file outside the project',
    )
    def test_init_does_not_write_through_a_planted_link(
            self,
            root: Path,
            tmp_path: Path,
    ) -> None:
        outside = tmp_path / 'outside.txt'
        rules = root / '.ontrail'
        rules.unlink()
        rules.symlink_to(outside)
        init(root)
        assert not outside.exists()

    @pytest.mark.xfail(
        strict=True,
        raises=TypeError,
        reason='each key of project.json replaces an attribute of the Trail',
    )
    def test_project_json_sets_only_the_id(self, root: Path) -> None:
        trail = Trail(root)
        record = dict(
            id=trail.id,
            dir='/elsewhere',
        )
        trail.json.path.write_text(json.dumps(record), encoding='utf-8')
        reopened = Trail(root)
        assert reopened.id == trail.id
        assert reopened.dir == root / '.trail'

    @pytest.mark.skipif(sys.platform == 'win32', reason='Windows refuses such a name')
    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason='the second line of the name becomes a rule of its own',
    )
    def test_a_folder_name_cannot_add_a_second_rule(self, root: Path) -> None:
        (root / 'private').mkdir()
        folder = root / 'data\nprivate'
        folder.mkdir()
        # Trail can refuse the name or escape it
        with suppress(ValueError):
            Trail(root).ontrail.add(str(folder))
        assert 'private/' not in Trail(root).ontrail

    @pytest.mark.skipif(sys.platform == 'win32', reason='Windows refuses such a name')
    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason='printing the event clears the screen',
    )
    def test_a_file_name_cannot_control_the_terminal(self, root: Path) -> None:
        path = root / '\x1b[2J.csv'
        path.touch()
        trail = Trail(root)
        event = next(
            event
            for event in trail.events
            if event.entry is trail.assets[path]
        )
        assert '\x1b' not in repr(event)

    @pytest.mark.skipif(sys.platform == 'win32', reason='Windows refuses such a name')
    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason='`trail ontrail *.csv` and `trail offtrail *.csv` clear the screen',
    )
    def test_a_command_does_not_print_control_characters(
            self,
            root: Path,
            monkeypatch: pytest.MonkeyPatch,
            capsys: pytest.CaptureFixture[str],
    ) -> None:
        (root / '\x1b[2J.csv').touch()
        Trail(root)
        monkeypatch.chdir(root)
        for command in ('ontrail', 'offtrail'):
            assert main([command, '*2J.csv']) == 0
        printed = capsys.readouterr()
        assert '2J.csv' in printed.out
        assert '\x1b' not in printed.out + printed.err


class TestRules:
    """A folder with an odd name, a broken link or no read permission must not break the rules."""

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason='the rule is read back as a comment',
    )
    def test_a_folder_that_starts_with_a_hash_stays_a_rule(self, root: Path) -> None:
        (root / '#raw').mkdir()
        trail = Trail(root)
        rule, = trail.ontrail.add('#raw')
        assert rule in Trail(root).ontrail

    @pytest.mark.xfail(strict=True, raises=AssertionError, reason='the pattern is a comment')
    def test_a_pattern_that_starts_with_a_hash_takes_files(self, root: Path) -> None:
        path = root / '#notes.txt'
        path.touch()
        trail = Trail(root)
        rule, = trail.ontrail.add('#*.txt')
        assert path in trail.assets
        assert rule in Trail(root).ontrail

    @pytest.mark.xfail(strict=True, raises=RuntimeError, reason='the project cannot be opened')
    def test_a_rule_for_a_link_to_itself_is_reported(self, root: Path) -> None:
        (root / 'loop').symlink_to('loop')
        (root / '.ontrail').write_text('./\n*.csv\nloop/\n', encoding='utf-8')
        trail = Trail(root)
        assert root / 'last.csv' in trail.assets
        warning, = trail.ontrail.warnings
        assert '.ontrail:3' in warning

    @pytest.mark.skipif(
        not hasattr(os, 'geteuid') or os.geteuid() == 0,
        reason='root can read every folder',
    )
    @pytest.mark.xfail(strict=True, raises=PermissionError, reason='the project cannot be opened')
    def test_a_folder_trail_cannot_read_is_skipped(
            self,
            root: Path,
            recwarn: pytest.WarningsRecorder,
    ) -> None:
        folder = root / 'data'
        folder.mkdir()
        (root / '.ontrail').write_text('data/*.csv\n./*.csv\n', encoding='utf-8')
        folder.chmod(0)
        try:
            trail = Trail(root)
        finally:
            folder.chmod(0o755)
        warning = str(recwarn.pop(UserWarning).message)
        assert str(folder) in warning
        assert root / 'last.csv' in trail.assets
