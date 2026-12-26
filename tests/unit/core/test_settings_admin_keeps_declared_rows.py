"""The settings admin shows the settings the platform declares, and deletes none.

A declared row is how the admin, the page builder's "turn on" link and the
switch itself find it; a deleted one is only recreated by the next ``migrate``.
A row nobody declares is read by nothing, so nobody is shown it.
"""

from __future__ import annotations

import pytest
from django.contrib.admin.sites import site
from django.http import HttpRequest
from django.test import RequestFactory
from extra_settings.models import Setting

from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

DECLARED = "LOYALTY_ENABLED"


def superuser_request() -> HttpRequest:
    request = RequestFactory().get("/admin/")
    request.user = UserAccountFactory(is_staff=True, is_superuser=True)
    return request


def test_a_declared_setting_cannot_be_deleted():
    declared, _created = Setting.objects.update_or_create(
        name=DECLARED, defaults={"value_type": "bool", "value_bool": True}
    )

    settings_admin = site._registry[Setting]
    assert not settings_admin.has_delete_permission(
        superuser_request(), declared
    )


def test_a_setting_nobody_declares_is_not_shown():
    Setting.objects.update_or_create(
        name=DECLARED, defaults={"value_type": "bool", "value_bool": True}
    )
    Setting.objects.create(
        name="STRAY_UNDECLARED_SETTING", value_type="bool", value_bool=False
    )

    shown = site._registry[Setting].get_queryset(superuser_request())

    assert list(
        shown.filter(
            name__in=[DECLARED, "STRAY_UNDECLARED_SETTING"]
        ).values_list("name", flat=True)
    ) == [DECLARED]
