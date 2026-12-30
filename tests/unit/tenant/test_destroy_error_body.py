"""The platform destroy API never puts exception text in its body."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from rest_framework.exceptions import ValidationError

from tenant.lifecycle import DestroyRefused
from tenant.views import TenantAdminViewSet

LEAK = "Refusing to destroy 'secret_schema': internal detail"


@pytest.mark.parametrize(
    ("refusal", "code"),
    [
        ("protected", "tenant_destroy_protected"),
        ("not_suspended", "tenant_destroy_not_suspended"),
        ("cooldown", "tenant_destroy_cooldown"),
        ("busy", "tenant_destroy_busy"),
    ],
)
def test_a_refused_destroy_carries_a_code_and_no_exception_text(refusal, code):
    view = TenantAdminViewSet()
    view.request = MagicMock()
    view._require_public_schema = MagicMock()
    view.get_object = MagicMock()

    with (
        patch(
            "tenant.views.destroy_tenant",
            side_effect=DestroyRefused("secret_schema", refusal, LEAK),
        ),
        pytest.raises(ValidationError) as caught,
    ):
        view.destroy(view.request)

    detail = caught.value.detail
    assert isinstance(detail, dict)
    detail_err = detail["detail"]
    assert not isinstance(detail_err, (list, dict))
    assert detail_err.code == code
    assert "secret_schema" not in str(caught.value.detail)
    assert "Refusing" not in str(caught.value.detail)
