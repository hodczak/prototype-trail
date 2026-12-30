"""
Trail against files written and read by the real libraries. They are in the `test-formats`
dependency group, not in `dev`. To run these tests:

    python -m pip install -e . --group dev --group test-formats
    python -m pytest --require-formats tests/test_writers.py

The lock file test needs Esri's File Geodatabase API and `g++`. The API is not on PyPI. Unpack a
release from https://github.com/Esri/file-geodatabase-api and set `FILEGDB_API` to its folder.
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

from trail import Trail
from trail.asset import DirAsset
from trail.event import (
    DirAssetAccessEvent,
    Event,
    FileAccessEvent,
    OnTrailAssetEvent,
    WatchdogEvent,
)

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='only inotify reports closes')


async def wait_until_log_holds(
        trail: Trail,
        count: int,
        kind: type[Event],
        timeout: float = 15,
) -> None:
    """Wait until the log holds `count` events of class `kind`."""
    async with asyncio.timeout(timeout):
        while len([event for event in trail.events if type(event) is kind]) < count:
            await asyncio.sleep(0.05)


def summarize_records_about_file(
        trail: Trail,
        name: str,
) -> list[str]:
    """The add and watchdog records about the file `name`, each as a short string."""
    out = []
    for event in trail.events:
        if (
            not isinstance(event, OnTrailAssetEvent | WatchdogEvent)
            or Path(event.path).name != name
        ):
            continue
        if isinstance(event, OnTrailAssetEvent):
            out.append('discovered')
        else:
            out.append(f'{type(event).__name__} {event.event_type}')
    return out


def make_trail_project(tmp_path: Path, rules: str) -> Trail:
    """A Trail on `tmp_path` whose `.ontrail` holds `./` and `rules`."""
    root = tmp_path.resolve()
    (root / '.ontrail').write_text(f'./\n{rules}', encoding='utf-8')
    out = Trail(root)
    return out


def test_a_geopackage_written_by_gdal(
        tmp_path: Path,
        import_format_library: Callable[[str], ModuleType],
) -> None:
    gpd = import_format_library('geopandas')
    shapely = import_format_library('shapely.geometry')
    trail = make_trail_project(tmp_path, '*.gpkg\n')
    path = trail.dir.parent / 'streets.gpkg'
    points = [shapely.Point(i * 0.01, i * 0.01) for i in range(500)]
    streets = gpd.GeoDataFrame({'name': [f's{i}' for i in range(500)]}, geometry=points, crs='EPSG:4326')

    async def run() -> None:
        session = trail.watchdog.session
        session.fold_settle = 0.3
        async with session:
            streets.to_file(path, driver='GPKG')
            await wait_until_log_holds(trail, 1, FileAccessEvent)
            await asyncio.sleep(0.5)
            streets.assign(speed=25).to_crs(3857).to_file(path, driver='GPKG')
            await wait_until_log_holds(trail, 2, FileAccessEvent)

    asyncio.run(run())
    # one record per write; SQLite's journal is never tracked
    assert summarize_records_about_file(trail, 'streets.gpkg') == [
        'discovered',
        'FileAccessEvent created',
        'FileAccessEvent modified',
    ]
    assert not [asset for asset in trail.assets if asset.path.name.endswith('-journal')]


def test_a_shapefile_written_by_gdal(
        tmp_path: Path,
        import_format_library: Callable[[str], ModuleType],
) -> None:
    gpd = import_format_library('geopandas')
    shapely = import_format_library('shapely.geometry')
    trail = make_trail_project(tmp_path, '*.shp\n')
    path = trail.dir.parent / 'roads.shp'
    points = [shapely.Point(i * 0.01, i * 0.01) for i in range(200)]
    roads = gpd.GeoDataFrame({'name': [f'r{i}' for i in range(200)]}, geometry=points, crs='EPSG:4326')

    async def run() -> None:
        session = trail.watchdog.session
        session.fold_settle = 0.3
        async with session:
            roads.to_file(path)
            await wait_until_log_holds(trail, 1, FileAccessEvent)
            await asyncio.sleep(0.5)
            roads.assign(lanes=2).to_crs(3857).to_file(path)
            await wait_until_log_holds(trail, 2, FileAccessEvent)

    asyncio.run(run())
    # five parts on disk, one asset and one record per write
    assert sorted(item.name for item in trail.dir.parent.iterdir() if item.name.startswith('roads')) == [
        'roads.cpg', 'roads.dbf', 'roads.prj', 'roads.shp', 'roads.shx',
    ]
    assert [asset.path.name for asset in trail.assets] == ['roads.shp']
    # GDAL deletes the old shapefile and writes a new one
    assert summarize_records_about_file(trail, 'roads.shp') == [
        'discovered',
        'FileAccessEvent created',
        'WatchdogEvent deleted',
        'FileAccessEvent created',
    ]
    for name in ('roads.shx', 'roads.dbf', 'roads.prj', 'roads.cpg'):
        assert summarize_records_about_file(trail, name) == []


def write_zarr_store(zarr: ModuleType, path: Path) -> None:
    """
    Write a store of ones at `path` in the default format of the installed zarr. It has one array
    for each way that format can name a chunk:

    - `nested` has a folder per dimension, such as `0/1`, or `c/0/1` in v3.
    - `dotted` has flat names, such as `0.1`, or `c.0.1` in v3.
    - `scalar` has no dimensions. Its only chunk is `0`, or `c` in v3.
    """
    is_v3 = int(zarr.__version__.split('.')[0]) >= 3
    group = zarr.open_group(str(path), mode='w')
    for name, shape, separator in (
        ('nested', (4, 4), '/'),
        ('dotted', (4, 4), '.'),
        ('scalar', (), '/'),
    ):
        kwargs = dict(
            shape=shape,
            chunks=tuple(2 for _ in shape),
            dtype='i4',
        )
        if is_v3:
            encoding = dict(name='default', separator=separator)
            array = group.create_array(name, **kwargs, chunk_key_encoding=encoding)
        else:
            array = group.create_dataset(name, **kwargs, dimension_separator=separator)
        array[...] = 1


def relative_file_names(path: Path) -> list[str]:
    """The path of each file below `path`, relative to it, sorted."""
    return sorted(
        item
        .relative_to(path)
        .as_posix()
        for item in path.rglob('*')
        if item.is_file()
    )


def names_outside_dirasset(path: Path) -> list[str]:
    """The names of the files below `path` that Trail does not count as part of the dirasset."""
    pattern = DirAsset(path=path).member_pattern
    return [
        name
        for name in relative_file_names(path)
        if not pattern.fullmatch(Path(name).name)
    ]


def dirasset_accesses_during(
        trail: Trail,
        action: Callable[[], object],
) -> list[DirAssetAccessEvent]:
    """The dirasset accesses Trail logs for `action`."""

    async def run() -> None:
        session = trail.watchdog.session
        session.idle_gap = 0.5
        async with session:
            action()
            await wait_until_log_holds(trail, 1, DirAssetAccessEvent)
            # long enough for a second access to be logged, if there is one
            await asyncio.sleep(2 * session.idle_gap)

    asyncio.run(run())
    return [
        event
        for event in trail.events
        if isinstance(event, DirAssetAccessEvent)
    ]


def test_a_zarr_store_read_by_zarr(
        tmp_path: Path,
        import_format_library: Callable[[str], ModuleType],
) -> None:
    zarr = import_format_library('zarr')
    path = tmp_path / 'cube.zarr'
    write_zarr_store(zarr, path)
    assert names_outside_dirasset(path) == []
    trail = make_trail_project(tmp_path, '*.zarr\n')

    def read_arrays() -> None:
        """Read all of each array through the group."""
        group = zarr.open_group(str(path), mode='r')
        for name in ('nested', 'dotted', 'scalar'):
            assert (group[name][...] == 1).all()

    [access] = dirasset_accesses_during(trail, read_arrays)
    assert access.entry is trail.assets[path]
    assert access.event_type == 'opened'
    assert access.started <= access.timestamp
    # each file is opened once, metadata and chunks alike
    assert access.count == {
        'opened': len(relative_file_names(path)),
        'created': 0,
        'modified': 0,
        'moved': 0,
        'deleted': 0,
    }


@pytest.mark.parametrize(('name', 'chunk_count'), [('nested', 4), ('dotted', 4), ('scalar', 1)])
def test_a_zarr_array_rewritten_by_zarr(
        tmp_path: Path,
        import_format_library: Callable[[str], ModuleType],
        name: str,
        chunk_count: int,
) -> None:
    zarr = import_format_library('zarr')
    path = tmp_path / 'cube.zarr'
    write_zarr_store(zarr, path)
    trail = make_trail_project(tmp_path, '*.zarr\n')

    def overwrite_chunks() -> None:
        """Open the array and write its chunks again."""
        array = zarr.open_array(str(path / name), mode='r+')
        array[...] = 2

    [access] = dirasset_accesses_during(trail, overwrite_chunks)
    assert access.event_type == 'modified'
    # a chunk renamed into place counts once. One written in place can count more than once
    assert access.count['modified'] >= chunk_count
    # the temporary files are not part of the store
    assert access.count['created'] == 0
    assert access.count['moved'] == 0
    assert access.count['deleted'] == 0
    assert [asset.path.name for asset in trail.assets] == ['cube.zarr']


def test_a_file_geodatabase_read_and_rewritten_by_gdal(
        tmp_path: Path,
        import_format_library: Callable[[str], ModuleType],
) -> None:
    gpd = import_format_library('geopandas')
    shapely = import_format_library('shapely.geometry')
    path = tmp_path / 'roads.gdb'
    points = [shapely.Point(i * 0.01, i * 0.01) for i in range(200)]
    roads = gpd.GeoDataFrame({'name': [f'r{i}' for i in range(200)]}, geometry=points, crs='EPSG:4326')
    roads.to_file(path, driver='OpenFileGDB', layer='roads')
    assert names_outside_dirasset(path) == []
    trail = make_trail_project(tmp_path, '*.gdb\n')

    [read] = dirasset_accesses_during(trail, lambda: gpd.read_file(path, layer='roads'))
    assert read.event_type == 'opened'
    assert read.count['opened'] == sum(read.count.values())

    def replace_layer() -> None:
        """Replace the layer `roads` with one that has another column."""
        roads.assign(surface='asphalt').to_file(path, driver='OpenFileGDB', layer='roads')

    [_, rewrite] = dirasset_accesses_during(trail, replace_layer)
    assert rewrite.event_type == 'modified'
    # replacing a layer adds `.freelist` files
    assert names_outside_dirasset(path) == []
    assert [asset.path.name for asset in trail.assets] == ['roads.gdb']


def test_lock_files_leave_a_read_by_esri_a_read(
        tmp_path: Path,
        import_format_library: Callable[[str], ModuleType],
        esri_gdb_reader: Path,
) -> None:
    gpd = import_format_library('geopandas')
    shapely = import_format_library('shapely.geometry')
    path = tmp_path / 'roads.gdb'
    points = [shapely.Point(i * 0.01, i * 0.01) for i in range(200)]
    roads = gpd.GeoDataFrame({'name': [f'r{i}' for i in range(200)]}, geometry=points, crs='EPSG:4326')
    roads.to_file(path, driver='OpenFileGDB', layer='roads')
    trail = make_trail_project(tmp_path, '*.gdb\n')
    locks = []

    def read_layer() -> None:
        """Read the layer `roads`. Add the lock files that exist while it is open to `locks`."""
        command = [str(esri_gdb_reader), str(path), 'roads']
        with subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as reader:
            assert reader.stdout.readline() == '200\n'
            locks.extend(path.glob('*.lock'))
        assert reader.returncode == 0

    [access] = dirasset_accesses_during(trail, read_layer)
    # the API creates lock files such as `_gdb.host.1234.5678.sr.lock`, and deletes them
    assert locks
    assert not list(path.glob('*.lock'))
    assert access.event_type == 'opened'
    assert access.count['opened'] == sum(access.count.values())
    assert [asset.path.name for asset in trail.assets] == ['roads.gdb']
