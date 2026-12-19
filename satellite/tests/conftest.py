"""Shared setup for the satellite tests.

No test starts a real ``codex app-server``: a session test that reaches
``AppServerClient.start`` without a mock client or an injected spawn would
run the installed Codex CLI and leave its daemon behind. The guard refuses
that spawn and fails the test at teardown even when the code under test
swallowed the refusal; a test that needs the real daemon opts out with the
``real_codex_app_server`` marker.
"""

import os
import pathlib
import sys

import pytest

from satellite import config as _satconfig
from satellite._vendored.app_server_client import AppServerClient

_REAL_CODEX_MARKER = "real_codex_app_server"

#: What the program computes from the home folder when its module loads:
#: (module, attribute, its place below the home). Each is pointed at the
#: test's own home (``test_tests_home.py`` holds this list to the source).
IMPORT_TIME_HOME = (
    ("satellite.config", "_DEFAULT_CONFIG_PATH", (_satconfig.OTODOCK_DIRNAME, "satellite.conf")),
    ("satellite.host.cli_versions", "_USER_NPM_PREFIX", (".npm-global",)),
)
_REAL_EXPANDUSER = os.path.expanduser
_REAL_PATH_EXPANDUSER = pathlib.Path.expanduser
#: The home folders read outside the tests' temp folders this test.
_OUTSIDE: list[str] = []
_TEMP_ROOT: list[pathlib.Path] = []


def _inside_the_temp_folders(answer: pathlib.Path) -> pathlib.Path:
    """``answer``, a home folder, or a refusal recorded for the teardown."""
    root = _TEMP_ROOT[0] if _TEMP_ROOT else None
    if root is None or not answer.resolve().is_relative_to(root):
        _OUTSIDE.append(str(answer))
        raise RuntimeError(
            f"a test reached a home folder outside its temp folder ({answer}): "
            "the program's tests run under the home folder conftest gives them")
    return answer


def _checked_home(cls=None) -> pathlib.Path:
    """``Path.home`` during a test, which every read of the program's own
    folder passes (``config.otodock_dir`` and each module that holds it by
    name): a home outside the tests' temp folders is refused before any
    caller writes there, and fails the test at its teardown."""
    return _inside_the_temp_folders(pathlib.Path(_REAL_EXPANDUSER("~")))


def _checked_expanduser(path):
    """``os.path.expanduser`` and ``Path.expanduser`` during a test, which
    read ``HOME`` without ``Path.home``: a ``~`` that names a home outside
    the tests' temp folders is refused as ``Path.home`` refuses it."""
    if os.fspath(path)[:1] in ("~", b"~"):
        _inside_the_temp_folders(pathlib.Path(_REAL_EXPANDUSER("~")))
    return _REAL_PATH_EXPANDUSER(path) if isinstance(path, pathlib.PurePath) else _REAL_EXPANDUSER(path)


@pytest.fixture(autouse=True)
def _home_is_a_temp_folder(tmp_path_factory, monkeypatch):
    """Every test of the program runs with a home folder of its own: the box
    that runs the suite has a live program under the real one. The home is a
    temp folder, what the modules computed from the home at import is pointed
    at it, and ``Path.home`` refuses any home outside the temp folders."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for module, attribute, parts in IMPORT_TIME_HOME:
        __import__(module)
        monkeypatch.setattr(sys.modules[module], attribute, home.joinpath(*parts))
    _TEMP_ROOT[:] = [tmp_path_factory.getbasetemp().resolve()]
    _OUTSIDE.clear()
    monkeypatch.setattr(pathlib.Path, "home", classmethod(_checked_home))
    monkeypatch.setattr(os.path, "expanduser", _checked_expanduser)
    monkeypatch.setattr(pathlib.Path, "expanduser", _checked_expanduser)
    yield home
    outside, _OUTSIDE[:] = list(_OUTSIDE), []
    if outside:
        pytest.fail(f"a test reached a home folder outside its temp folder: {', '.join(outside)}",
                    pytrace=False)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        f"{_REAL_CODEX_MARKER}: the test may start a real codex app-server",
    )


@pytest.fixture(autouse=True)
def _refuse_real_codex_app_server(request, monkeypatch):
    if request.node.get_closest_marker(_REAL_CODEX_MARKER):
        yield
        return
    real_start = AppServerClient.start
    refused: list[str] = []

    async def start(self, init_params):
        if self._spawn is None:
            refused.append(self._label)
            raise RuntimeError(
                "a test started a real codex app-server: patch the session's "
                f"daemon with a mock client or mark the test {_REAL_CODEX_MARKER}"
            )
        return await real_start(self, init_params)

    monkeypatch.setattr(AppServerClient, "start", start)
    yield
    if refused:
        pytest.fail(
            f"a real codex app-server start was refused ({', '.join(refused)}): "
            f"patch the session's daemon with a mock client or mark the test "
            f"{_REAL_CODEX_MARKER}",
            pytrace=False,
        )


_STREAM_READS = (".stdout.read", ".stderr.read", ".stdout.readline", ".stderr.readline",
                 ".stdout.readexactly", ".stdout.readuntil")


@pytest.fixture(autouse=True)
def _fake_streams_answer_bytes(monkeypatch):
    """A fake process's stream that answers a read with anything but bytes
    fails the test at once: an ``AsyncMock`` process answers every read
    with a mock, never ``b""``, and a reader looping to end-of-stream on it
    spins and records every call until the kernel ends the run (a proxy
    test grew to 13 GB that way, 2026-11-11). Give the fake a real
    ``asyncio.StreamReader``, fed and closed with ``feed_eof()``."""
    from unittest import mock
    execute = mock.AsyncMockMixin._execute_mock_call

    async def _checked(self, /, *args, **kwargs):
        result = await execute(self, *args, **kwargs)
        if not isinstance(result, (bytes, bytearray)) and self._extract_mock_name().endswith(_STREAM_READS):
            raise AssertionError(
                f"{self._extract_mock_name()} answered {type(result).__name__}, not bytes: give the "
                "fake process a real asyncio.StreamReader (feed_data, then feed_eof)")
        return result
    monkeypatch.setattr(mock.AsyncMockMixin, "_execute_mock_call", _checked)


@pytest.fixture(autouse=True)
def _no_update_claim_left():
    """An update claimed by one test (``claim_update``) is not another's."""
    from satellite.transport import lifecycle_update
    lifecycle_update.release_update()
    lifecycle_update._stopping.clear()
    yield
    lifecycle_update.release_update()
    lifecycle_update._stopping.clear()


@pytest.fixture
def python_without_tar_filter(monkeypatch):
    """``tarfile`` as python.org's last 3.10 for Windows has it: no
    ``data_filter``, and an ``extractall`` that takes no ``filter``."""
    import tarfile
    real = tarfile.TarFile.extractall

    def extractall(self, path=".", members=None, *, numeric_owner=False):
        return real(self, path, members, numeric_owner=numeric_owner, filter="fully_trusted")
    monkeypatch.delattr(tarfile, "data_filter")
    monkeypatch.setattr(tarfile.TarFile, "extractall", extractall)
