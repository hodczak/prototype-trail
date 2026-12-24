from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from prompt_toolkit.formatted_text import fragment_list_to_text

from trail import Trail
from trail.asset import Asset, DirAsset
from trail.cli.console import Console
from trail.dir import Dir
from trail.event import DirMovedEvent, Event, FileAccessEvent, OnTrailAssetEvent, WatchdogEvent

SECRET = '.secret'


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A project that takes `*.csv` and `*.zarr`, with `a.csv` and an offtrailed `.secret` folder."""
    (tmp_path / '.ontrail').write_text('./\n*.csv\n*.zarr\n', encoding='utf-8')
    (tmp_path / 'a.csv').write_text('a\n', encoding='utf-8')
    (tmp_path / SECRET).mkdir()
    return tmp_path


@pytest.fixture
def trail(root: Path) -> Iterator[Trail]:
    """The Trail of `root`. At the end, its log must not name the `.secret` folder."""
    out = Trail(root)
    yield out
    log = out.events.jsonl.path.read_text(encoding='utf-8')
    assert SECRET not in log


def events_logged_by_renames(
        trail: Trail,
        *renames: tuple[Path, Path],
) -> list[Event]:
    """Rename each pair of paths while the session runs, and return the events it logged."""
    previous = len(trail.events)

    async def run() -> None:
        async with trail.watchdog.session as session:
            for source, destination in renames:
                source.rename(destination)
            # leaving the context waits for the rest, once the first event has arrived
            async with asyncio.timeout(5):
                while not session.last:
                    await asyncio.sleep(0.01)

    asyncio.run(run())
    out = list(trail.events.select[previous:])
    return out


def paths_of_only_move(events: list[Event]) -> tuple[str | None, str | None]:
    """The source and destination of the one event in `events`, which must be a move."""
    [move] = events
    assert isinstance(move, WatchdogEvent)
    assert move.event_type == 'moved'
    out = (move.src_path, move.dest_path)
    return out


class TestOfftrailMoves:
    """Moves between offtrailed and ontrailed paths. The log never names the offtrailed path."""

    def test_a_file_moved_to_an_offtrailed_path_keeps_its_asset(
            self,
            root: Path,
            trail: Trail,
    ) -> None:
        path = root / 'a.csv'
        hidden = root / SECRET / 'a.csv'
        asset: Asset = trail.assets[path]
        logged = events_logged_by_renames(trail, (path, hidden))
        assert paths_of_only_move(logged) == (str(path), None)
        assert logged[0].entry is asset
        assert asset.path == path
        assert hidden not in trail.assets

        restored = Trail(root)
        assert restored.assets.ids == [asset.id]
        assert restored.assets[path].id == asset.id
        assert restored.events[logged[0].id].dest_path is None

    @pytest.mark.parametrize('is_one_run', [True, False])
    def test_a_file_that_comes_back_is_the_same_asset(
            self,
            root: Path,
            trail: Trail,
            is_one_run: bool,
    ) -> None:
        path = root / 'a.csv'
        hidden = root / SECRET / 'a.csv'
        asset: Asset = trail.assets[path]
        if is_one_run:
            [departure, arrival] = events_logged_by_renames(trail, (path, hidden), (hidden, path))
        else:
            [departure] = events_logged_by_renames(trail, (path, hidden))
            [arrival] = events_logged_by_renames(trail, (hidden, path))
        assert paths_of_only_move([departure]) == (str(path), None)
        assert paths_of_only_move([arrival]) == (None, str(path))
        assert departure.entry is asset
        assert arrival.entry is asset
        assert trail.assets.ids == [asset.id]

    def test_an_offtrailed_file_that_replaces_a_tracked_one_is_a_write(
            self,
            root: Path,
            trail: Trail,
    ) -> None:
        path = root / 'a.csv'
        temporary = root / SECRET / 'a.csv'
        temporary.write_text('new\n', encoding='utf-8')
        [write] = events_logged_by_renames(trail, (temporary, path))
        assert isinstance(write, FileAccessEvent)
        assert write.event_type == 'modified'
        assert write.src_path == str(path)

    def test_a_path_offtrailed_by_hand_is_private_too(
            self,
            root: Path,
            trail: Trail,
    ) -> None:
        path = root / 'a.csv'
        removed = root / 'removed.csv'
        removed.write_text('r\n', encoding='utf-8')
        trail.assets.scan(removed)
        trail.offtrail(removed)
        renamed = root / 'renamed.csv'
        [addition, *arrival] = events_logged_by_renames(trail, (removed, renamed))
        assert isinstance(addition, OnTrailAssetEvent)
        assert paths_of_only_move(arrival) == (None, str(renamed))
        departure = events_logged_by_renames(trail, (path, removed))
        assert paths_of_only_move(departure) == (str(path), None)

    def test_an_asset_tracked_in_an_offtrailed_folder_is_named(self, root: Path) -> None:
        hidden = root / SECRET / 'explicit.csv'
        hidden.write_text('e\n', encoding='utf-8')
        trail = Trail(root)
        asset: Asset = trail.ontrail(hidden)
        path = root / 'explicit.csv'
        logged = events_logged_by_renames(trail, (hidden, path))
        assert paths_of_only_move(logged) == (str(hidden), str(path))
        assert trail.assets[path] is asset

    def test_a_move_from_a_path_that_is_only_untracked_is_not_logged(
            self,
            root: Path,
            trail: Trail,
    ) -> None:
        notes = root / 'notes.txt'
        notes.write_text('n\n', encoding='utf-8')
        [addition] = events_logged_by_renames(trail, (notes, root / 'notes.csv'))
        assert isinstance(addition, OnTrailAssetEvent)

    def test_a_folder_moved_to_an_offtrailed_path_and_back(
            self,
            root: Path,
            trail: Trail,
    ) -> None:
        folder = root / 'folder'
        hidden = root / SECRET / 'folder'
        nested = folder / 'nested'
        nested.mkdir(parents=True)
        paths = [folder / 'b.csv', nested / 'c.csv']
        for path in paths:
            path.write_text('x\n', encoding='utf-8')
        assets: list[Asset] = list(trail.assets.scan(folder))
        assert [asset.path for asset in assets] == paths

        [departure] = events_logged_by_renames(trail, (folder, hidden))
        assert isinstance(departure, DirMovedEvent)
        assert paths_of_only_move([departure]) == (str(folder), None)
        relatives = ['b.csv', str(Path('nested', 'c.csv'))]
        assert departure.assets == dict(zip(relatives, assets, strict=True))
        assert [asset.path for asset in assets] == paths

        # a file added while the folder was offtrailed is new
        (hidden / 'd.csv').write_text('x\n', encoding='utf-8')
        [addition, arrival] = events_logged_by_renames(trail, (hidden, folder))
        added = folder / 'd.csv'
        assert isinstance(addition, OnTrailAssetEvent)
        assert addition.path == str(added)
        assert isinstance(arrival, DirMovedEvent)
        assert paths_of_only_move([arrival]) == (None, str(folder))
        assert arrival.assets == {
            **departure.assets,
            'd.csv': addition.entry,
        }

        restored = Trail(root)
        assert restored.assets.ids == trail.assets.ids
        assert [
            restored.assets[asset.id]
            .path
            for asset in assets
        ] == paths
        for event in (departure, arrival):
            replayed: DirMovedEvent = restored.events[event.id]
            assert replayed.to_record() == event.to_record()

    def test_a_file_that_left_with_its_folder_comes_back_alone(
            self,
            root: Path,
            trail: Trail,
    ) -> None:
        folder = root / 'folder'
        hidden = root / SECRET / 'folder'
        folder.mkdir()
        path = folder / 'b.csv'
        path.write_text('x\n', encoding='utf-8')
        [asset] = trail.assets.scan(folder)
        events_logged_by_renames(trail, (folder, hidden))
        folder.mkdir()
        # the asset kept its path, but a file renamed there is its return and not a write
        [arrival] = events_logged_by_renames(trail, (hidden / 'b.csv', path))
        assert paths_of_only_move([arrival]) == (None, str(path))
        assert arrival.entry is asset

    def test_only_the_offtrailed_files_of_a_moved_folder_are_private(self, root: Path) -> None:
        (root / '.offtrail').write_text('.*\n./public/b.csv\n./staging/c.csv\n', encoding='utf-8')
        staging = root / 'staging'
        staging.mkdir()
        for name in ('b.csv', 'c.csv', 'd.csv'):
            (staging / name).write_text('x\n', encoding='utf-8')
        trail = Trail(root)
        public = root / 'public'
        logged = events_logged_by_renames(trail, (staging, public))
        moves = {
            paths_of_only_move([event]): list(event.assets)
            for event in logged
            if isinstance(event, DirMovedEvent)
        }
        assert moves == {
            (str(staging), None): ['b.csv'],
            (None, str(public)): ['c.csv'],
            (str(staging), str(public)): ['d.csv'],
        }

    def test_a_dirasset_moved_to_an_offtrailed_path_and_back(
            self,
            root: Path,
            trail: Trail,
    ) -> None:
        cube = root / 'cube.zarr'
        hidden = root / SECRET / 'cube.zarr'
        hidden.mkdir()
        (hidden / 'zarr.json').write_text('{}\n', encoding='utf-8')
        [addition, *arrival] = events_logged_by_renames(trail, (hidden, cube))
        assert isinstance(addition, OnTrailAssetEvent)
        assert paths_of_only_move(arrival) == (None, str(cube))
        asset = trail.assets[cube]
        assert isinstance(asset, DirAsset)

        departure = events_logged_by_renames(trail, (cube, hidden))
        assert paths_of_only_move(departure) == (str(cube), None)
        returned = events_logged_by_renames(trail, (hidden, cube))
        assert paths_of_only_move(returned) == (None, str(cube))
        assert returned[0].entry is asset

    def test_a_dir_moved_to_an_offtrailed_path_and_back(self, root: Path) -> None:
        data = root / 'data'
        data.mkdir()
        with (root / '.ontrail').open('a', encoding='utf-8') as file:
            file.write('data/\n')
        trail = Trail(root)
        directory: Dir = trail.dirs[data]
        hidden = root / SECRET / 'data'
        with pytest.warns(UserWarning, match='is named by .ontrail but was moved'):
            departure = events_logged_by_renames(trail, (data, hidden))
        assert paths_of_only_move(departure) == (str(data), None)
        arrival = events_logged_by_renames(trail, (hidden, data))
        assert paths_of_only_move(arrival) == (None, str(data))
        assert departure[0].entry is directory
        assert arrival[0].entry is directory
        restored = Trail(root)
        for event in (*departure, *arrival):
            assert isinstance(event, DirMovedEvent)
            assert restored.events[event.id].entry is restored.dirs[data]

    def test_an_arrival_whose_registration_was_declined_is_replayed(
            self,
            root: Path,
            trail: Trail,
    ) -> None:
        hidden = root / SECRET / 'b.csv'
        hidden.write_text('b\n', encoding='utf-8')
        path = root / 'b.csv'
        [addition, arrival] = events_logged_by_renames(trail, (hidden, path))
        trail.events.finalize([], [addition.id])
        restored = Trail(root)
        assert restored.assets[path].id == arrival.entry.id

    def test_the_offtrailed_path_is_shown_as_none(
            self,
            root: Path,
            trail: Trail,
    ) -> None:
        path = root / 'a.csv'
        hidden = root / SECRET / 'a.csv'
        [departure, arrival] = events_logged_by_renames(trail, (path, hidden), (hidden, path))
        assert f'src_path={path}, dest_path=None, event_type=moved' in repr(departure)
        assert f'src_path=None, dest_path={path}, event_type=moved' in repr(arrival)
        assert arrival.path == str(path)

        console = Console(trail, root)
        rows = [
            fragment_list_to_text(row).strip()
            for row in console.feed._renderer.render(arrival, 0)
        ]
        assert 'src_path: None' in rows
        assert 'dest_path: a.csv' in rows
