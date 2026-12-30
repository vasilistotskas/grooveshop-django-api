"""The guard that fails a test which leaves a mock in a first-party module
(`tests/utils/mock_leaks.py`, installed by `tests/conftest.py` and
`tests_mt/conftest.py`) does what it says.

The scan is proved in this process on modules the test builds. The hook is
proved in a pytest process of its own, because a test it fails is a test
that fails this one too.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

from tests.utils.mock_leaks import (
    first_party_packages,
    mocks_in_first_party_modules,
)

REPO_ROOT = Path(__file__).resolve().parents[3]

_MODULE = "core._mock_leak_probe"


@pytest.fixture
def probe_module(monkeypatch):
    """A module the scan reads as first-party (by its name), empty."""
    module = types.ModuleType(_MODULE)
    monkeypatch.setitem(sys.modules, _MODULE, module)
    return module


def _held_by_probe() -> list[str]:
    return [
        name
        for module, name, _ in mocks_in_first_party_modules()
        if module == _MODULE
    ]


def test_the_first_party_packages_are_the_import_linter_roots():
    packages = first_party_packages()

    assert {"core", "order", "tenant", "shipping_acs"} <= packages
    assert "tests" not in packages
    assert "django" not in packages


@pytest.mark.parametrize(
    "kind",
    [
        mock.Mock,
        mock.MagicMock,
        mock.AsyncMock,
        mock.NonCallableMock,
        mock.NonCallableMagicMock,
        mock.PropertyMock,
    ],
)
def test_every_kind_of_mock_is_seen(probe_module, kind):
    probe_module.leaked = kind()

    assert _held_by_probe() == ["leaked"]


def test_a_mock_with_a_spec_is_seen_by_its_type_not_its_class(probe_module):
    """A spec makes `mock.__class__` answer as the spec'd class, and so
    makes `isinstance(mock, NonCallableMock)` rely on the type alone."""
    probe_module.leaked = mock.MagicMock(spec=dict)

    assert _held_by_probe() == ["leaked"]


def test_real_values_are_not_mocks(probe_module):
    probe_module.function = len
    probe_module.klass = mock.MagicMock
    probe_module.sentinel = mock.sentinel.value
    probe_module.default = mock.DEFAULT
    probe_module.anything = mock.ANY
    probe_module.number = 3

    assert _held_by_probe() == []


def test_a_module_outside_the_first_party_packages_is_not_read(monkeypatch):
    other = types.ModuleType("not_first_party_probe")
    other.__dict__["leaked"] = mock.MagicMock()
    monkeypatch.setitem(sys.modules, "not_first_party_probe", other)

    assert [
        module
        for module, _, _ in mocks_in_first_party_modules()
        if module == "not_first_party_probe"
    ] == []


def test_a_lazy_import_proxy_is_read_without_resolving_it(
    probe_module, tmp_path
):
    """`vars(module)` returns the proxy; reading the name would import it,
    and a name that cannot be imported would raise here."""
    source = tmp_path / "lazy_holder_probe.py"
    source.write_text("lazy import module_that_does_not_exist_probe\n")
    spec = importlib.util.spec_from_file_location("lazy_holder_probe", source)
    assert spec is not None and spec.loader is not None
    holder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(holder)
    proxy = vars(holder)["module_that_does_not_exist_probe"]
    assert type(proxy) is types.LazyImportType
    probe_module.module_that_does_not_exist_probe = proxy

    assert _held_by_probe() == []
    assert vars(probe_module)["module_that_does_not_exist_probe"] is proxy
    assert "module_that_does_not_exist_probe" not in sys.modules


def test_an_object_whose_class_attribute_has_effects_is_not_asked(
    probe_module,
):
    """`isinstance` falls back to `obj.__class__`, which on a `LazyObject`
    runs its setup: the scan looks at `type(obj)` only."""
    asked = []

    class Spy:
        @property
        def __class__(self):
            asked.append("__class__")
            return Spy

    probe_module.spy = Spy()

    assert _held_by_probe() == []
    assert asked == []


_INNER_CONFTEST = """\
from tests.utils.mock_leaks import (  # noqa: F401
    pytest_runtest_setup,
    pytest_runtest_teardown,
)
"""

_INNER_TESTS = """\
import sys
import types
from unittest import mock

import pytest

MODULE = "core._mock_leak_inner"
module = types.ModuleType(MODULE)
sys.modules[MODULE] = module


def test_clean_before():
    pass


def test_a_patch_that_ends_with_the_test_is_fine():
    module.value = 1
    with mock.patch.object(module, "value", mock.MagicMock()):
        pass


@pytest.fixture
def patcher_stopped_by_its_fixture():
    patcher = mock.patch.object(module, "value", mock.MagicMock(), create=True)
    patcher.start()
    yield
    patcher.stop()


def test_a_patcher_its_fixture_stops_is_fine(patcher_stopped_by_its_fixture):
    assert isinstance(module.value, mock.MagicMock)


def test_that_leaves_a_mock():
    module.leaked = mock.MagicMock()


def test_after_the_leak():
    pass


@pytest.fixture(scope="module")
def patch_held_by_a_module_fixture():
    with mock.patch.object(module, "held", mock.MagicMock(), create=True):
        yield


def test_a_module_fixture_holds_its_patch(patch_held_by_a_module_fixture):
    assert isinstance(module.held, mock.MagicMock)


def test_the_module_fixture_still_holds_it(patch_held_by_a_module_fixture):
    assert isinstance(module.held, mock.MagicMock)


class TestAPatcherOfTheClass:
    @classmethod
    def setup_class(cls):
        cls.patcher = mock.patch.object(
            module, "of_class", mock.MagicMock(), create=True
        )
        cls.patcher.start()

    @classmethod
    def teardown_class(cls):
        cls.patcher.stop()

    def test_holds_it(self):
        assert isinstance(module.of_class, mock.MagicMock)


@pytest.fixture(scope="module")
def another_module_fixture():
    yield


def test_that_leaves_a_mock_beside_a_new_module_fixture(
    another_module_fixture,
):
    module.leaked_late = mock.MagicMock()
"""


def test_the_hook_fails_the_test_that_leaves_a_mock_and_only_that_one(
    tmp_path,
):
    (tmp_path / "conftest.py").write_text(_INNER_CONFTEST)
    (tmp_path / "test_inner.py").write_text(_INNER_TESTS)
    environment = {
        key: value
        for key, value in os.environ.items()
        # CI forces colour (PY_COLORS, FORCE_COLOR); the asserts read plain
        # text, and --color=no below makes the inner run print it.
        if key not in {"DJANGO_SETTINGS_MODULE", "PY_COLORS", "FORCE_COLOR"}
    }
    environment["PYTHONPATH"] = str(REPO_ROOT)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "--color=no",
            "-o",
            "asyncio_default_fixture_loop_scope=function",
            "--rootdir",
            str(tmp_path),
            "-rE",
            str(tmp_path),
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    shown = f"{result.stdout}\n{result.stderr}"

    assert result.returncode == 1, shown
    assert "9 passed, 2 errors" in result.stdout, shown
    assert "ERROR test_inner.py::test_that_leaves_a_mock " in result.stdout, (
        shown
    )
    assert "core._mock_leak_inner.leaked (left by" in result.stdout, shown
    # A leak in a test that set up a wider-scoped fixture is reported once
    # that fixture is torn down (here the last test of the module), still
    # named after the test that left it.
    assert (
        "core._mock_leak_inner.leaked_late (left by test_inner.py::"
        "test_that_leaves_a_mock_beside_a_new_module_fixture)"
    ) in result.stdout, shown
    for held in ("value", "held", "of_class"):
        assert f"core._mock_leak_inner.{held} " not in result.stdout, shown
