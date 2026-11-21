from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from trail import Trail
from trail.event import (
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


def test_a_geopackage_written_by_gdal(tmp_path: Path) -> None:
    gpd = pytest.importorskip('geopandas')
    shapely = pytest.importorskip('shapely.geometry')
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


def test_a_shapefile_written_by_gdal(tmp_path: Path) -> None:
    gpd = pytest.importorskip('geopandas')
    shapely = pytest.importorskip('shapely.geometry')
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
