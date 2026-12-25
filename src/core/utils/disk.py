"""How full the volume behind a folder is."""

from __future__ import annotations

import shutil
from pathlib import Path


def free_percent(folder: str | Path) -> float:
    """How much of the volume of *folder*, which need not be there yet, can
    still be written, in percent."""
    path = Path(folder)
    while not path.exists():
        path = path.parent
    usage = shutil.disk_usage(path)
    return 100 * usage.free / usage.total
