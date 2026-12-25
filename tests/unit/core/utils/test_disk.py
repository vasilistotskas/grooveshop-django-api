from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest

from core.utils import disk


@pytest.mark.parametrize("folder", ["", "not/there/yet"])
def test_how_much_of_the_volume_is_free(tmp_path, folder):
    usage = SimpleNamespace(total=400, used=300, free=60)

    with mock.patch.object(disk.shutil, "disk_usage", return_value=usage) as of:
        assert disk.free_percent(tmp_path / folder) == 15

    of.assert_called_once_with(tmp_path)
