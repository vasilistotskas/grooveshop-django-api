"""Assertions on a task published through ``tenant.celery.dispatch_on_commit``.

The helper publishes with ``task.apply_async(args=..., kwargs=...,
headers={"_schema_name": ...})``, so a test that patched ``task.delay`` no
longer sees the call. Patch ``apply_async`` and assert with these.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from unittest import mock

from celery.app.trace import build_tracer


def assert_published_once(
    published: mock.Mock,
    args: Sequence[Any] | None = None,
    kwargs: Mapping[str, Any] | None = None,
) -> None:
    """The patched ``apply_async`` ran once, with these task arguments."""
    published.assert_called_once()
    call = published.call_args.kwargs
    if args is not None:
        assert call["args"] == list(args)
    if kwargs is not None:
        assert call["kwargs"] == dict(kwargs)
    assert "_schema_name" in call["headers"]


def apply_in(
    store: Any,
    task: Any,
    args: Sequence[Any],
    kwargs: Mapping[str, Any] | None = None,
    *,
    task_id: str,
) -> Any:
    """Run *task* as a worker runs one copy of a dispatch: in *store*
    (``TenantTask`` binds the store the ``_schema_name`` header names) and
    under *task_id*, the id every copy of the dispatch carries."""
    return task.apply(
        args,
        kwargs,
        task_id=task_id,
        headers={"_schema_name": store.schema_name},
        throw=True,
    )


def trace_attempt(
    store: Any,
    task: Any,
    args: Sequence[Any],
    kwargs: Mapping[str, Any] | None = None,
    *,
    retries: int,
) -> Any:
    """Run attempt number *retries* of *task* in *store* as a worker traces
    it: not eagerly, so a retry is published rather than run in place. Patch
    ``task.apply_async`` to catch that publish."""
    tracer = build_tracer(
        task.name, task, eager=False, propagate=False, app=task.app
    )
    return tracer(
        "attempt-id",
        args,
        kwargs or {},
        {
            "id": "attempt-id",
            "retries": retries,
            "headers": {"_schema_name": store.schema_name},
        },
    )
