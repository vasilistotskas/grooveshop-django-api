"""The server-side event logs (``admin.event_log``) are read-only: a superuser
reads them, and only the scheduled purge removes a row, which is what says an
order's purchase was already sent."""

from __future__ import annotations

import pytest
from django.contrib import admin
from django.test import RequestFactory

from ga4_mp.models import Ga4MpEventLog
from google_ads_dm.models import GoogleAdsDmEventLog
from user.factories.account import UserAccountFactory


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Ga4MpEventLog, GoogleAdsDmEventLog])
def test_a_superuser_reads_a_row_and_cannot_add_change_or_delete_it(model):
    request = RequestFactory().get("/")
    request.user = UserAccountFactory(is_staff=True, is_superuser=True)
    model_admin = admin.site.get_model_admin(model)
    row = model.objects.create()

    assert model_admin.has_view_permission(request, row)
    assert not model_admin.has_add_permission(request)
    assert not model_admin.has_change_permission(request, row)
    assert not model_admin.has_delete_permission(request, row)
    assert "delete_selected" not in model_admin.get_actions(request)
