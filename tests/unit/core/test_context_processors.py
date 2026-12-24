"""``core.context_processors.metadata`` costs nothing until a template
reads it.

A context processor runs for every template rendered with a
``RequestContext`` - Unfold renders each ``{% component %}`` that way -
so the admin dashboard used to resolve the tenant's contact email 59
times per page (118 ``extra_settings`` queries) for values no admin
template reads.
"""

from __future__ import annotations

from unittest import mock

import pytest
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.template import engines
from django.test import RequestFactory

from core.context_processors import metadata
from tests.utils.staff import (
    bind_store_tenant,
    stamp_platform_identity,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory


def _request():
    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    return request


def test_nothing_is_resolved_until_read():
    with (
        mock.patch("core.context_processors.tenant_contact_email") as email,
        mock.patch("core.context_processors.tenant_site_name") as name,
        mock.patch("core.context_processors.get_tenant_base_url") as url,
    ):
        metadata(_request())

    email.assert_not_called()
    name.assert_not_called()
    url.assert_not_called()


def test_a_template_that_reads_a_value_gets_it():
    template = engines["django"].from_string(
        "{{ INFO_EMAIL }}|{% if INFO_EMAIL %}set{% endif %}"
    )
    with mock.patch(
        "core.context_processors.tenant_contact_email",
        return_value="shop@example.com",
    ):
        context = metadata(_request())
        rendered = template.render(context)

    assert rendered == "shop@example.com|set"


def test_request_details_only_for_superusers():
    request = _request()
    assert dict(metadata(request)["REQUEST_DETAILS"]) == {}


@pytest.mark.django_db
def test_on_a_store_a_customers_own_flag_shows_nothing():
    customer = UserAccountFactory(num_addresses=0, is_superuser=True)
    request = _request()
    request.user = customer
    previous = bind_store_tenant(store_tenant("home_diagnostics"))
    try:
        as_customer = dict(metadata(request)["REQUEST_DETAILS"])
        request.user = stamp_platform_identity(customer)
        as_platform = dict(metadata(request)["REQUEST_DETAILS"])
    finally:
        unbind_store_tenant(previous)

    assert as_customer == {}
    assert sorted(as_platform) == ["cookies", "headers", "meta"]


def test_version_is_the_release_wherever_the_process_runs(
    monkeypatch, tmp_path
):
    """``VERSION`` is ``settings.RELEASE_VERSION``. It used to open
    ``pyproject.toml`` relative to the working directory and answered
    ``0.0.0`` from anywhere else."""
    monkeypatch.chdir(tmp_path)

    assert metadata(_request())["VERSION"] == settings.RELEASE_VERSION
