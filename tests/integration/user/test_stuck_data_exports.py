"""Stuck GDPR data exports must not block future requests or strand bundles.

A ``UserDataExport`` left in ``PENDING`` or ``PROCESSING`` past twice
``CELERY_TASK_TIME_LIMIT`` is dead: ``request_data_export`` and
``cleanup_expired_data_exports`` remove any bundle on disk, mark the row
``FAILED`` and never let it block a new request. Account erasure also removes
any bundle written before the worker saved ``file_path``.
"""

from __future__ import annotations

import os
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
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
