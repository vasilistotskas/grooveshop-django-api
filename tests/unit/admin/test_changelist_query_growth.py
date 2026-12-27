"""No changelist may pay one query per row.

For every admin the project registers, the changelist is rendered with
2 rows and then with 6, and the two renders must run the same number of
queries. A per-row query - a translation, a foreign key, a count read
by a list column or an expandable section - shows up as the difference.

The rows are built by ``tests.utils.admin_rows``; a new admin it cannot
build a row for fails ``test_every_first_party_admin_is_covered``.
"""

from __future__ import annotations

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from tests.utils.admin_rows import EXEMPT, builder_for, registered_models
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


def test_every_first_party_admin_is_covered():
    missing = sorted(
        model._meta.label
        for model in registered_models()
        if model._meta.label not in EXEMPT and builder_for(model) is None
    )
    assert not missing, (
        "admins with no way to build rows - add a BUILDERS entry or an "
        f"EXEMPT reason: {missing}"
    )


@pytest.mark.parametrize(
    "model",
    [
        pytest.param(model, id=model._meta.label)
        for model in registered_models()
        if model._meta.label not in EXEMPT
    ],
)
def test_the_changelist_costs_the_same_for_more_rows(model):
    build = builder_for(model)
    assert build is not None
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    url = reverse(
        f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist"
    )

    def measure() -> int:
        # The first render re-fills whatever the new rows invalidated
        # (the sidebar's cached counts); only the second is measured.
        client.get(url)
        with CaptureQueriesContext(connection) as queries:
            assert client.get(url).status_code == 200
        return len(queries.captured_queries)

    for _ in range(2):
        build()
    before_rows = model._default_manager.count()
    few = measure()

    for _ in range(4):
        build()
    assert model._default_manager.count() >= before_rows + 4, (
        "the builder did not add rows; the comparison would prove nothing"
    )
    assert measure() == few
