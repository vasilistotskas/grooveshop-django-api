"""A ceiling for the memory of work whose size someone else chose."""

from __future__ import annotations

import resource
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def at_most_more(size: int) -> Generator[None]:
    """Let the block take *size* bytes of address space more than the process
    has now: past it an allocation raises ``MemoryError`` here, where the
    kernel would kill every process of the container.

    The limit is the process's, so it is for a Celery task, which has the
    process to itself, and not for a request. A lower limit that is already
    there stays.

    The caller catches the ``MemoryError``: Celery stops the whole worker when
    one escapes a task.
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    pages = int(Path("/proc/self/statm").read_text().split()[0])
    limits = [pages * resource.getpagesize() + size, soft, hard]
    lowest = min(limit for limit in limits if limit != resource.RLIM_INFINITY)
    resource.setrlimit(resource.RLIMIT_AS, (lowest, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_AS, (soft, hard))
