from __future__ import annotations

import importlib
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

from trail.trail import Trail
from trail.watchdog import WatchdogSession


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add the `--require-formats` option."""
    parser.addoption(
        '--require-formats',
        action='store_true',
        help='fail a test whose format library is missing, instead of skipping it',
    )


def pytest_configure(config: pytest.Config) -> None:
    """Register the `init_record` marker."""
    config.addinivalue_line('markers', 'init_record: keep the initialized record of a new project')


@pytest.fixture(autouse=True)
def skip_initialized_record_unless_marked(
        request: pytest.FixtureRequest,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A new project logs an initialized record first. Tests that count positions in a new project's
    log predate it, so it is left out unless a test is marked `init_record`.
    """
    if request.node.get_closest_marker('init_record') is None:
        monkeypatch.setattr(Trail, '_log_init', lambda self: None)


@pytest.fixture(autouse=True)
def zero_watchdog_settle_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set the watchdog settle wait to 0 so tests stop quickly."""
    monkeypatch.setattr(WatchdogSession, 'settle', 0)


@pytest.fixture(autouse=True)
def isolate_jupyter_runtime_dir(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep Jupyter runtime files in `tmp_path`, so tests ignore the user's servers."""
    monkeypatch.setenv('JUPYTER_RUNTIME_DIR', str(tmp_path / 'runtime'))


@pytest.fixture
def import_format_library(request: pytest.FixtureRequest) -> Callable[[str], ModuleType]:
    """
    A function that imports a library of the `test-formats` dependency group by name. If it is
    missing, the test is skipped, or fails under `--require-formats`.
    """
    if request.config.getoption('--require-formats'):
        return importlib.import_module
    return pytest.importorskip


@pytest.fixture
def esri_gdb_reader(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """
    The program `gdb_reader.cpp`, compiled against Esri's File Geodatabase API. The variable
    `FILEGDB_API` names the folder of the API. If it is not set, the test is skipped, or fails
    under `--require-formats`.
    """
    folder = os.environ.get('FILEGDB_API')
    if not folder:
        msg = "FILEGDB_API does not name the folder of Esri's File Geodatabase API"
        if request.config.getoption('--require-formats'):
            pytest.fail(msg)
        pytest.skip(msg)
    api = Path(folder).resolve()
    source = Path(__file__).with_name('gdb_reader.cpp')
    out = tmp_path_factory.mktemp('gdb_reader') / 'gdb_reader'
    command = [
        'g++',
        f'-I{api}/include',
        str(source),
        f'-L{api}/lib',
        f'-Wl,-rpath,{api}/lib',
        '-lFileGDBAPI',
        '-lfgdbunixrtl',
        '-o',
        str(out),
    ]
    subprocess.run(command, check=True)
    return out
