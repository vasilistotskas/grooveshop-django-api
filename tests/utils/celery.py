"""Typed readers for Celery retry configuration and ``Retry.sig`` in tests.

A Celery ``Task`` declares ``autoretry_for``, ``retry_backoff``,
``retry_backoff_max`` and ``retry_jitter`` only when configured with retry
options, and ``Retry.sig`` is optional. These helpers narrow them at test
call sites instead of promising them on every task or retry in the stubs.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from celery.canvas import Signature
from celery.exceptions import Retry


@runtime_checkable
class AutoretryTask(Protocol):
    autoretry_for: tuple[type[BaseException], ...]


@runtime_checkable
class BackoffRetryTask(AutoretryTask, Protocol):
    retry_backoff: bool | int
    retry_backoff_max: int
    retry_jitter: bool


def autoretry_for(task: object) -> tuple[type[BaseException], ...]:
    """*task*'s ``autoretry_for`` tuple, failing when the task sets none."""
    assert isinstance(task, AutoretryTask), task
    return task.autoretry_for


def backoff_retry_task(task: object) -> BackoffRetryTask:
    """*task* narrowed to one declaring the full retry-backoff policy."""
    assert isinstance(task, BackoffRetryTask), task
    return task


def retry_signature(retry: Retry) -> Signature:
    """*retry.sig*, failing when the retry carries no signature."""
    assert retry.sig is not None, retry
    return retry.sig
