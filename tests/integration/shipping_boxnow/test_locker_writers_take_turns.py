"""The writers of a store's lockers take turns instead of deadlocking.

Production, five nights of seven to 2026-12-01: the 02:00 partner sync and
the hourly catalogue both wrote ``BoxNowLocker`` rows at once, each in an
order of its own, and PostgreSQL killed the catalogue as a deadlock
(django #896). Every write transaction now takes the store's locker lock
first (``shipping_boxnow.locks.writing_lockers``).
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.sites import site
from django.db import connection, transaction
from django_tenants.utils import schema_context

from core.db.locks import LockWaitRanOut
from shipping_boxnow.catalogue import apply_catalogues
from shipping_boxnow.factories import BoxNowLockerFactory
from shipping_boxnow.locks import writing_lockers
from shipping_boxnow.models import BoxNowLocker
from shipping_boxnow.services.lockers import BoxNowLockers

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def writer_elsewhere():
    """Hold the store's locker lock on another connection until the test
    ends, as a sync batch or a catalogue apply holds it."""
    release = threading.Event()
    threads = []
    schema = connection.schema_name

    def hold(held: threading.Event) -> None:
        try:
            with schema_context(schema), writing_lockers():
                held.set()
                release.wait(20)
        finally:
            connection.close()

    def start() -> None:
        held = threading.Event()
        thread = threading.Thread(target=hold, args=(held,))
        thread.start()
        threads.append(thread)
        assert held.wait(20)

    yield start
    release.set()
    for thread in threads:
        thread.join()


def _lock_timeout_300ms() -> None:
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '300ms'")


def test_the_catalogue_waits_for_another_writer(writer_elsewhere):
    locker = BoxNowLockerFactory(
        external_id="1", country_code="GR", compartment_sizes=[]
    )
    writer_elsewhere()

    with (
        patch("shipping_boxnow.catalogue.sizes_exist", return_value=True),
        pytest.raises(LockWaitRanOut),
        transaction.atomic(),
    ):
        _lock_timeout_300ms()
        apply_catalogues({"GR": {"1": [[1, 2], 1.0]}})

    locker.refresh_from_db()
    assert locker.compartment_sizes == []


def test_a_catalogue_that_changes_nothing_takes_no_turn(writer_elsewhere):
    BoxNowLockerFactory(
        external_id="1",
        country_code="GR",
        compartment_sizes=[1, 2],
        availability_probability=1.0,
    )
    writer_elsewhere()

    with (
        patch("shipping_boxnow.catalogue.sizes_exist", return_value=True),
        transaction.atomic(),
    ):
        _lock_timeout_300ms()
        result = apply_catalogues({"GR": {"1": [[1, 2], 1.0]}})

    assert result == {"updated": 1, "unknown": 0}


def test_the_admin_bulk_delete_waits_for_another_writer(writer_elsewhere):
    locker = BoxNowLockerFactory(external_id="1")
    writer_elsewhere()

    with pytest.raises(LockWaitRanOut), transaction.atomic():
        _lock_timeout_300ms()
        site._registry[BoxNowLocker].delete_queryset(
            MagicMock(), BoxNowLocker.objects.filter(pk=locker.pk)
        )

    assert BoxNowLocker.objects.filter(pk=locker.pk).exists()


def test_the_partner_sync_waits_for_another_writer(writer_elsewhere):
    client = MagicMock()
    client.return_value.partner_id = "1"
    client.return_value.list_destinations.return_value = [
        {
            "id": "7",
            "locationType": "apm",
            "name": "Locker 7",
            "title": "7",
            "lat": "37.9750",
            "lng": "23.7350",
            "country": "GR",
        }
    ]
    writer_elsewhere()

    with (
        patch("shipping_boxnow.client.BoxNowClient", client),
        pytest.raises(LockWaitRanOut),
        transaction.atomic(),
    ):
        _lock_timeout_300ms()
        BoxNowLockers.sync_lockers()

    assert not BoxNowLocker.objects.filter(external_id="7").exists()


def test_two_writers_crossing_the_same_rows_take_turns():
    """The production deadlock's shape: one writer locks A then B, the
    other B then A. Each now waits for the other's commit instead."""
    first = BoxNowLockerFactory(external_id="1", title="first")
    second = BoxNowLockerFactory(external_id="2", title="second")
    schema = connection.schema_name
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        (this_writer,) = cursor.fetchone()
    holding_first = threading.Event()
    saw_it_wait = threading.Event()
    errors: list[BaseException] = []

    def waits_for_the_lock(pid: int) -> bool:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s "
                "AND locktype = 'advisory' AND NOT granted)",
                [pid],
            )
            return cursor.fetchone()[0]

    def writes_first_then_second() -> None:
        try:
            with schema_context(schema), writing_lockers():
                BoxNowLocker.objects.filter(pk=first.pk).update(title="a1")
                holding_first.set()
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if waits_for_the_lock(this_writer):
                        saw_it_wait.set()
                        break
                    time.sleep(0.02)
                BoxNowLocker.objects.filter(pk=second.pk).update(title="a2")
        except BaseException as error:
            errors.append(error)
        finally:
            connection.close()

    other = threading.Thread(target=writes_first_then_second)
    other.start()
    assert holding_first.wait(20)

    with writing_lockers():
        BoxNowLocker.objects.filter(pk=second.pk).update(title="b2")
        BoxNowLocker.objects.filter(pk=first.pk).update(title="b1")
    other.join()

    assert errors == []
    assert saw_it_wait.is_set(), "the second writer did not wait for the first"
    assert set(BoxNowLocker.objects.values_list("title", flat=True)) == {
        "b1",
        "b2",
    }
