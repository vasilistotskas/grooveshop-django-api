"""Stuck GDPR data exports must not block future requests or strand bundles.

A ``UserDataExport`` left in ``PENDING`` or ``PROCESSING`` past twice
``CELERY_TASK_TIME_LIMIT`` is dead: ``request_data_export`` and
``cleanup_expired_data_exports`` remove any bundle on disk, mark the row
``FAILED`` and never let it block a new request. Account erasure also removes
any bundle written before the worker saved ``file_path``.
"""

from __future__ import annotations

import os
import threading
from datetime import timedelta
from smtplib import SMTPServerDisconnected
from unittest.mock import patch

import pytest
from celery.exceptions import Retry
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connections, transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from user.models.data_export import UserDataExport
from user.services import gdpr
from user.tasks import cleanup_expired_data_exports, export_user_data_task

User = get_user_model()

pytestmark = pytest.mark.django_db

_STUCK_AGE = timedelta(seconds=2 * settings.CELERY_TASK_TIME_LIMIT + 60)


@pytest.fixture
def client_and_user():
    user = User.objects.create_user(
        email="stuck-subject@example.gr", password="pw", username="stuck_subj"
    )
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


def test_stuck_pending_export_is_failed_and_replaced(
    client_and_user, django_capture_on_commit_callbacks, tmp_path
):
    client, user = client_and_user
    stuck = UserDataExport.objects.create(
        user=user, status=UserDataExport.Status.PENDING
    )
    UserDataExport.objects.filter(pk=stuck.pk).update(
        updated_at=timezone.now() - _STUCK_AGE
    )
    url = reverse("user-account-request-data-export", args=[user.pk])

    with (
        override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)),
        patch.object(export_user_data_task, "apply_async") as apply_async,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = client.post(url)

    assert response.status_code == status.HTTP_202_ACCEPTED
    new_id = response.json()["id"]
    assert new_id != stuck.id

    stuck.refresh_from_db()
    assert stuck.status == UserDataExport.Status.FAILED
    assert stuck.error_message != ""
    assert stuck.file_path == ""
    assert stuck.file_size is None

    apply_async.assert_called_once()
    assert apply_async.call_args.kwargs["args"] == [new_id]


def test_fresh_pending_export_is_returned_and_queues_nothing(
    client_and_user, django_capture_on_commit_callbacks, tmp_path
):
    client, user = client_and_user
    fresh = UserDataExport.objects.create(
        user=user, status=UserDataExport.Status.PENDING
    )
    url = reverse("user-account-request-data-export", args=[user.pk])

    with (
        override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)),
        patch.object(export_user_data_task, "apply_async") as apply_async,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = client.post(url)

    assert response.status_code == status.HTTP_202_ACCEPTED
    assert response.json()["id"] == fresh.id
    fresh.refresh_from_db()
    assert fresh.status == UserDataExport.Status.PENDING
    apply_async.assert_not_called()


def test_cleanup_removes_orphan_bundle_and_fails_stuck_processing_export(
    client_and_user, tmp_path
):
    _, user = client_and_user
    stuck = UserDataExport.objects.create(
        user=user, status=UserDataExport.Status.PROCESSING
    )
    UserDataExport.objects.filter(pk=stuck.pk).update(
        updated_at=timezone.now() - _STUCK_AGE
    )

    with override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)):
        location = gdpr.get_export_location()
        abs_path = os.path.join(location, f"{user.id}/{stuck.uuid}.json")
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "wb") as fh:
            fh.write(b'{"profile": {}}')

        result = cleanup_expired_data_exports.apply().get()

    assert result == {
        "status": "success",
        "expired": 0,
        "failed": 1,
        "stranded": 0,
    }
    assert not os.path.exists(abs_path)
    stuck.refresh_from_db()
    assert stuck.status == UserDataExport.Status.FAILED
    assert stuck.error_message != ""
    assert stuck.file_path == ""
    assert stuck.file_size is None


def test_stuck_export_with_unremovable_bundle_is_stranded_but_does_not_block(
    client_and_user, django_capture_on_commit_callbacks, tmp_path
):
    client, user = client_and_user
    stuck = UserDataExport.objects.create(
        user=user, status=UserDataExport.Status.PROCESSING
    )
    UserDataExport.objects.filter(pk=stuck.pk).update(
        updated_at=timezone.now() - _STUCK_AGE
    )
    url = reverse("user-account-request-data-export", args=[user.pk])

    with override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)):
        location = gdpr.get_export_location()
        abs_path = os.path.join(location, f"{user.id}/{stuck.uuid}.json")
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "wb") as fh:
            fh.write(b'{"profile": {}}')

        with patch("os.remove", side_effect=OSError("read-only volume")):
            cleanup_result = cleanup_expired_data_exports.apply().get()

        assert cleanup_result == {
            "status": "success",
            "expired": 0,
            "failed": 0,
            "stranded": 1,
        }
        assert os.path.exists(abs_path)
        stuck.refresh_from_db()
        assert stuck.status == UserDataExport.Status.PROCESSING

        with (
            patch("os.remove", side_effect=OSError("read-only volume")),
            patch.object(export_user_data_task, "apply_async") as apply_async,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = client.post(url)

    assert response.status_code == status.HTTP_202_ACCEPTED
    new_id = response.json()["id"]
    assert new_id != stuck.id
    stuck.refresh_from_db()
    assert stuck.status == UserDataExport.Status.PROCESSING
    apply_async.assert_called_once()
    assert apply_async.call_args.kwargs["args"] == [new_id]


def test_erasure_removes_bundle_when_file_path_is_empty(
    client_and_user, tmp_path
):
    _, user = client_and_user
    stuck = UserDataExport.objects.create(
        user=user, status=UserDataExport.Status.PROCESSING
    )

    with override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)):
        location = gdpr.get_export_location()
        abs_path = os.path.join(location, f"{user.id}/{stuck.uuid}.json")
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "wb") as fh:
            fh.write(b'{"profile": {}}')

        counts = gdpr.anonymise_and_delete_user(user)

    assert counts["export_files_deleted"] == 1
    assert not os.path.exists(abs_path)


def test_the_list_never_shows_a_dead_export_as_in_progress(
    client_and_user, tmp_path
):
    """The storefront offers a new request only while the newest export is not
    in progress, so it has to learn that one died from the list."""
    client, user = client_and_user
    stuck = UserDataExport.objects.create(
        user=user, status=UserDataExport.Status.PROCESSING
    )
    UserDataExport.objects.filter(pk=stuck.pk).update(
        updated_at=timezone.now() - _STUCK_AGE
    )

    with override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)):
        response = client.get(
            reverse("user-account-data-exports", args=[user.pk])
        )

    assert response.status_code == status.HTTP_200_OK
    assert [
        (export["id"], export["status"])
        for export in response.json()["results"]
    ] == [(stuck.id, "failed")]


def _files(root) -> list[str]:
    return [name for _dir, _dirs, names in os.walk(root) for name in names]


def test_an_export_given_up_on_in_the_queue_does_no_work(
    client_and_user, tmp_path, mailoutbox
):
    """Its task runs after all, once the worker is back: the user has asked
    for another since, and gets one file and one email."""
    _, user = client_and_user
    late = UserDataExport.objects.create(user=user)
    UserDataExport.objects.filter(pk=late.pk).update(
        updated_at=timezone.now() - _STUCK_AGE
    )

    with override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)):
        assert gdpr.fail_stuck_exports(gdpr.stuck_before(), user=user) == (1, 0)
        result = export_user_data_task.apply(args=[late.pk]).get()

        assert result == {"status": "skipped", "reason": "export_not_wanted"}
        assert _files(tmp_path) == []
    late.refresh_from_db()
    assert late.status == UserDataExport.Status.FAILED
    assert mailoutbox == []


def test_a_retry_takes_up_the_export_its_last_attempt_failed(
    client_and_user, tmp_path
):
    _, user = client_and_user
    export = UserDataExport.objects.create(
        user=user,
        status=UserDataExport.Status.FAILED,
        error_message="The database was restarted.",
    )

    with override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)):
        result = export_user_data_task.apply(args=[export.pk], retries=1).get()

        assert result["status"] == "success"
        assert _files(tmp_path) == [f"{export.uuid}.json"]
    export.refresh_from_db()
    assert export.status == UserDataExport.Status.READY
    assert export.error_message == ""


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("retry_first", [True, False])
def test_a_request_made_as_a_retry_starts_leaves_one_export(
    client_and_user, retry_first
):
    """Each decides on what the other is about to change, so the second waits
    for the first: the retry's export answers the request, or the request's
    makes the retry give way."""
    _, user = client_and_user
    failed = UserDataExport.objects.create(
        user=user, status=UserDataExport.Status.FAILED
    )

    def retry():
        return gdpr.claim_export(failed.pk, retrying=True)

    def request():
        return gdpr.request_export(user)

    first, second = (retry, request) if retry_first else (request, retry)
    results = []

    def run_second():
        try:
            results.append(second())
        finally:
            connections.close_all()

    thread = threading.Thread(target=run_second)
    with transaction.atomic():
        first()
        thread.start()
        thread.join(timeout=1)
        waited = thread.is_alive()
    thread.join(timeout=30)

    assert waited
    if retry_first:
        assert results == [(failed, False)]
    else:
        assert results == [None]
    assert UserDataExport.objects.unfinished().filter(user=user).count() == 1


def test_a_retry_gives_way_to_the_export_asked_for_since(
    client_and_user, tmp_path, mailoutbox
):
    """Between two attempts the row says FAILED, so the user can ask again."""
    _, user = client_and_user
    failed = UserDataExport.objects.create(
        user=user, status=UserDataExport.Status.FAILED
    )
    UserDataExport.objects.create(user=user)

    with override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)):
        result = export_user_data_task.apply(args=[failed.pk], retries=1).get()

        assert result == {"status": "skipped", "reason": "export_not_wanted"}
        assert _files(tmp_path) == []
    failed.refresh_from_db()
    assert failed.status == UserDataExport.Status.FAILED
    assert mailoutbox == []


def test_an_account_erased_while_its_export_is_compiled_leaves_no_bundle(
    client_and_user, tmp_path, mailoutbox
):
    _, user = client_and_user
    export = UserDataExport.objects.create(user=user)
    compile_user_data = gdpr.compile_user_data

    def erase_meanwhile(subject):
        payload = compile_user_data(subject)
        gdpr.anonymise_and_delete_user(User.objects.get(pk=subject.pk))
        return payload

    with (
        override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)),
        patch.object(gdpr, "compile_user_data", erase_meanwhile),
    ):
        result = export_user_data_task.apply(args=[export.pk]).get()

        assert result == {"status": "skipped", "reason": "export_not_wanted"}
        assert _files(tmp_path) == []
    assert mailoutbox == []


def test_a_bundle_the_disk_had_no_room_for_is_removed(
    client_and_user, tmp_path
):
    _, user = client_and_user
    export = UserDataExport.objects.create(user=user)

    def full_disk(path, mode):
        with open(path, mode) as handle:
            handle.write(b"half of it")
        raise OSError(28, "No space left on device")

    with (
        override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)),
        patch("user.services.gdpr.open", full_disk, create=True),
    ):
        with pytest.raises(Retry):
            export_user_data_task.apply(args=[export.pk])

        assert _files(tmp_path) == []
    export.refresh_from_db()
    assert export.status == UserDataExport.Status.FAILED
    assert "No space left" in export.error_message


def test_a_bundle_that_cannot_be_reached_is_not_taken_for_absent(
    client_and_user, tmp_path
):
    """A folder that may not be read hides its files from
    ``os.path.exists``: the row keeps naming the bundle."""
    _, user = client_and_user
    stuck = UserDataExport.objects.create(user=user)
    UserDataExport.objects.filter(pk=stuck.pk).update(
        updated_at=timezone.now() - _STUCK_AGE
    )

    with (
        override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)),
        patch("os.remove", side_effect=PermissionError(13, "denied")),
    ):
        assert gdpr.fail_stuck_exports(gdpr.stuck_before()) == (0, 1)
    stuck.refresh_from_db()
    assert stuck.status == UserDataExport.Status.PENDING


def test_an_export_that_gives_way_does_not_stay_in_progress(
    client_and_user, django_capture_on_commit_callbacks, tmp_path
):
    """Two requests at the same moment make two exports. The older gives way,
    and must not answer the next request as the one in progress."""
    client, user = client_and_user
    older, newer = [UserDataExport.objects.create(user=user) for _ in range(2)]

    with override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)):
        for export in (older, newer):
            export_user_data_task.apply(args=[export.pk]).get()
        older.refresh_from_db()
        newer.refresh_from_db()
        assert (older.status, newer.status) == ("failed", "ready")

        with (
            patch.object(export_user_data_task, "apply_async") as apply_async,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = client.post(
                reverse("user-account-request-data-export", args=[user.pk])
            )

    assert response.json()["id"] not in {older.pk, newer.pk}
    apply_async.assert_called_once()


def test_a_copy_of_the_task_that_fails_keeps_the_finished_bundle(
    client_and_user, tmp_path
):
    _, user = client_and_user
    export = UserDataExport.objects.create(user=user)

    def finished_by_the_other_copy(subject):
        gdpr.store_export(export.pk, b"{}")
        raise ValueError("this copy failed")

    with override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)):
        with (
            patch.object(gdpr, "compile_user_data", finished_by_the_other_copy),
            pytest.raises(ValueError, match="this copy failed"),
        ):
            export_user_data_task.apply(args=[export.pk])

        assert _files(tmp_path) == [f"{export.uuid}.json"]
    export.refresh_from_db()
    assert export.is_ready


def test_an_email_that_fails_leaves_the_export_to_download(
    client_and_user, tmp_path, mailoutbox
):
    _, user = client_and_user
    export = UserDataExport.objects.create(user=user)
    compile_user_data = gdpr.compile_user_data
    compiled = []

    def count(subject):
        compiled.append(subject.pk)
        return compile_user_data(subject)

    with (
        override_settings(PRIVATE_MEDIA_ROOT=str(tmp_path)),
        patch.object(gdpr, "compile_user_data", count),
    ):
        with (
            patch(
                "user.tasks.send_email",
                side_effect=SMTPServerDisconnected("gone"),
            ),
            pytest.raises(Retry),
        ):
            export_user_data_task.apply(args=[export.pk])
        export.refresh_from_db()
        assert export.is_ready
        assert _files(tmp_path) == [f"{export.uuid}.json"]

        export_user_data_task.apply(args=[export.pk], retries=1).get()

    export.refresh_from_db()
    assert export.is_ready
    assert compiled == [user.pk]
    assert [mail.to for mail in mailoutbox] == [[user.email]]
