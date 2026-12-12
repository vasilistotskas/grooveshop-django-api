"""A locker writer that waited past the statement timeout for another
writer's lock is retried, not dropped until the next scheduled run."""

from __future__ import annotations

from unittest import mock

import pytest
from celery.exceptions import Retry

from core.db.locks import LockWaitRanOut
from shipping_boxnow import tasks


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(
        tasks, "_skip_if_boxnow_unconfigured", lambda _name: False
    )


def _lock_wait() -> LockWaitRanOut:
    return LockWaitRanOut("shipping_boxnow.boxnowlocker")


def test_the_catalogue_is_retried_after_a_lock_wait(configured):
    with (
        mock.patch(
            "shipping_boxnow.catalogue.apply_catalogues",
            side_effect=_lock_wait(),
        ),
        pytest.raises(Retry) as raised,
    ):
        tasks.apply_boxnow_locker_catalogue.apply(args=({"GR": {}},))

    assert isinstance(raised.value.exc, LockWaitRanOut)


def test_the_locker_sync_is_retried_after_a_lock_wait(configured):
    with (
        mock.patch(
            "shipping_boxnow.services.lockers.BoxNowLockers.sync_lockers",
            side_effect=_lock_wait(),
        ),
        pytest.raises(Retry) as raised,
    ):
        tasks.sync_boxnow_lockers.apply()

    assert isinstance(raised.value.exc, LockWaitRanOut)
