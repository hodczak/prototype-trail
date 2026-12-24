from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

import pytest

from trail import Trail
from trail.asset import Asset, DirAsset
from trail.event import DirMovedEvent, Event, OnTrailAssetEvent, WatchdogEvent


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A project that tracks `*.csv` and `*.zarr`, with two csvs and a store in `folder`."""
    (tmp_path / '.ontrail').write_text('./\n*.csv\n*.zarr\n', encoding='utf-8')
    nested = tmp_path / 'folder' / 'nested'
    nested.mkdir(parents=True)
    (tmp_path / 'folder' / 'a.csv').write_text('a\n', encoding='utf-8')
    (nested / 'b.csv').write_text('b\n', encoding='utf-8')
    store = nested / 'cube.zarr'
    store.mkdir()
    (store / 'zarr.json').write_text('{}', encoding='utf-8')
    (tmp_path / 'outside.csv').write_text('outside\n', encoding='utf-8')
    return tmp_path


def events_logged_while_moving(
        trail: Trail,
        *moves: tuple[Path, Path],
) -> list[Event]:
    """Rename each source to its destination with the watchdog on, and return the new events."""
    previous = len(trail.events)

    async def run() -> None:
        async with trail.watchdog.session:
            for source, destination in moves:
                count = len(trail.events)
                source.rename(destination)
                async with asyncio.timeout(5):
                    while len(trail.events) == count:
                        await asyncio.sleep(0.01)

    asyncio.run(run())
    out = list(trail.events.select[previous:])
    return out


def decline_events(
        trail: Trail,
        is_declined: Callable[[Event], bool],
) -> None:
    """Delete the events that match from the log, as declining them in triage does."""
    declined = [
        event.id
        for event in trail.events
        if is_declined(event)
    ]
    assert declined
    trail.events.finalize(accepted=[], declined=declined)


def test_a_directory_move_is_one_event_with_every_asset_inside(root: Path) -> None:
    trail = Trail(root)
    source = root / 'folder'
    destination = root / 'renamed'
    a: Asset = trail.assets[source / 'a.csv']
    b: Asset = trail.assets[source / 'nested' / 'b.csv']
    cube: DirAsset = trail.assets[source / 'nested' / 'cube.zarr']
    identifiers = trail.assets.ids.copy()

    [moved] = events_logged_while_moving(trail, (source, destination))

    assert isinstance(moved, DirMovedEvent)
    assert moved.event_type == 'moved'
    assert moved.src_path == str(source)
    assert moved.dest_path == str(destination)
    assert moved.entry is None
    assert moved.assets == {
        'a.csv': a,
        str(Path('nested', 'b.csv')): b,
        str(Path('nested', 'cube.zarr')): cube,
    }
    assert a.path == destination / 'a.csv'
    assert b.path == destination / 'nested' / 'b.csv'
    assert cube.path == destination / 'nested' / 'cube.zarr'
    metadata = cube.path.stat()
    assert cube.inode == (metadata.st_dev, metadata.st_ino)
    assert trail.assets.ids == identifiers

    # the one record repaths every asset again on a reload
    restored = Trail(root)
    assert len(restored.events) == len(trail.events)
    assert restored.assets.ids == identifiers
    assert restored.assets[b.path].id == b.id
    assert restored.assets[cube.path].id == cube.id
    replayed: DirMovedEvent = restored.events[moved.id]
    assert replayed.to_record() == moved.to_record()
    assert replayed.assets['a.csv'] is restored.assets[a.id]


def test_the_record_holds_each_asset_by_its_id(root: Path) -> None:
    trail = Trail(root)
    a: Asset = trail.assets[root / 'folder' / 'a.csv']
    events_logged_while_moving(trail, (root / 'folder', root / 'renamed'))
    lines = trail.events.jsonl.path.read_text(encoding='utf-8').splitlines()
    record = json.loads(lines[-1])
    assert record['cls'] == 'DirMovedEvent'
    assert record['entry'] is None
    assert record['assets']['a.csv'] == a.id


def test_a_directory_without_assets_or_a_dir_moves_unlogged(root: Path) -> None:
    trail = Trail(root)
    empty = root / 'empty'
    empty.mkdir()
    events: list[Event] = events_logged_while_moving(
        trail,
        # the second move shows that the first one was seen and not logged
        (root / 'folder', root / 'renamed'),
    )
    assert len(events) == 1
    previous = len(trail.events)

    async def run() -> None:
        async with trail.watchdog.session:
            empty.rename(root / 'still-empty')
            (root / 'last.csv').write_text('last\n', encoding='utf-8')
            async with asyncio.timeout(5):
                while root / 'last.csv' not in trail.assets:
                    await asyncio.sleep(0.01)

    asyncio.run(run())
    assert not any(
        isinstance(event, DirMovedEvent)
        for event in trail.events.select[previous:]
    )


def test_a_dirasset_move_stays_an_event_about_the_dirasset(root: Path) -> None:
    trail = Trail(root)
    source = root / 'folder' / 'nested' / 'cube.zarr'
    cube: DirAsset = trail.assets[source]
    # a file that is not part of the store is an asset of its own
    notes = source / 'notes.md'
    notes.write_text('notes\n', encoding='utf-8')
    note: Asset = trail.ontrail(notes)
    destination = root / 'moved.zarr'

    events: list[Event] = events_logged_while_moving(trail, (source, destination))

    moves = [
        event
        for event in events
        if event.get.event_type == 'moved'
    ]
    assert [type(event) for event in moves] == [WatchdogEvent, DirMovedEvent]
    store_move, contents_move = moves
    assert store_move.entry is cube
    assert contents_move.entry is None
    assert contents_move.assets == {'notes.md': note}
    assert trail.assets[destination] is cube
    assert trail.assets[destination / 'notes.md'] is note


def test_a_stale_path_follows_the_asset_that_was_there(root: Path) -> None:
    trail = Trail(root)
    folder = root / 'folder'
    renamed = root / 'renamed'
    a: Asset = trail.assets[folder / 'a.csv']
    b: Asset = trail.assets[folder / 'nested' / 'b.csv']
    events_logged_while_moving(
        trail,
        # `a` leaves the folder before the folder moves, so the folder's move does not take it
        (folder / 'a.csv', root / 'first.csv'),
        (folder, renamed),
        # `b` lands on the name `a` would have, had it stayed
        (renamed / 'nested' / 'b.csv', renamed / 'a.csv'),
    )
    events = trail.events
    assert events.moved_from(folder / 'a.csv') is a
    assert events.moved_from(folder / 'nested' / 'b.csv') is b
    assert events.moved_from(renamed / 'nested' / 'b.csv') is b
    assert b.path == renamed / 'a.csv'
    assert events.moved_from(folder / 'unknown.csv') is None
    assert events.moved_from(folder) is None


def test_a_move_is_replayed_after_an_earlier_move_was_declined(root: Path) -> None:
    trail = Trail(root)
    outside: Asset = trail.assets[root / 'outside.csv']
    folder = root / 'folder'
    renamed = root / 'renamed'
    events: list[Event] = events_logged_while_moving(
        trail,
        (root / 'outside.csv', folder / 'inside.csv'),
        (folder, renamed),
    )
    assert [type(event) for event in events] == [WatchdogEvent, DirMovedEvent]
    decline_events(trail, lambda event: event is events[0])
    # the record of the folder's move says where the asset was in it
    restored = Trail(root)
    assert restored.assets[renamed / 'inside.csv'].id == outside.id


def test_a_move_is_replayed_without_an_asset_the_log_forgot(root: Path) -> None:
    trail = Trail(root)
    a: Asset = trail.assets[root / 'folder' / 'a.csv']
    b: Asset = trail.assets[root / 'folder' / 'nested' / 'b.csv']
    renamed = root / 'renamed'
    [moved] = events_logged_while_moving(trail, (root / 'folder', renamed))
    decline_events(trail, lambda event: event.entry is a)
    restored = Trail(root)
    replayed: DirMovedEvent = restored.events[moved.id]
    assert 'a.csv' not in replayed.assets
    assert restored.assets[renamed / 'nested' / 'b.csv'].id == b.id
    # `.ontrail` takes the file again, as a new asset
    again: Asset = restored.assets[renamed / 'a.csv']
    assert again.id != a.id
    assert isinstance(restored.events.select[-1], OnTrailAssetEvent)


def test_a_move_is_selected_by_an_asset_it_took(root: Path) -> None:
    trail = Trail(root)
    a: Asset = trail.assets[root / 'folder' / 'a.csv']
    outside: Asset = trail.assets[root / 'outside.csv']
    [moved] = events_logged_while_moving(trail, (root / 'folder', root / 'renamed'))
    select = trail.events.select
    assert select(f'assets={a.id}').ids == [moved.id]
    assert not select(f'assets={outside.id}')
    assert moved.id not in select(f'assets!={a.id}')
    assert moved.id in select(f'assets!={outside.id}')
    assert select('cls=WatchdogEvent event_type=moved').ids == [moved.id]


def test_a_repr_counts_the_assets_past_its_limit(
        root: Path,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    trail = Trail(root)
    [moved] = events_logged_while_moving(trail, (root / 'folder', root / 'renamed'))
    details = dict(moved.details())
    assert sorted(details['assets']) == sorted(moved.assets)
    monkeypatch.setattr(DirMovedEvent, 'repr_limit', 1)
    details = dict(moved.details())
    assert details['assets'] == [next(iter(moved.assets)), '<2 others>']
    assert '<2 others>' in repr(moved)
