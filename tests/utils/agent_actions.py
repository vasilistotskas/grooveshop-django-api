"""Actions and a write scope declared for the tests of ``agent.actions``.

No action ships before the first area's (django#988), so the tests
declare their own under a scope of their own, ``admin:test:write``, bound
to the ``product`` and ``texts`` apps with ceiling A. Its permission is
``texts.change_textoverride``, which a STAFF role lacks (store texts are
read-only to STAFF) and an ADMIN holds, so each role check can be seen
on its own. ``with_test_scope()`` adds it to
the scope tables for as long as a test needs it; build a ``Registry`` of
these actions inside it, since the registry checks a declaration's scope
when it is built.

The action sets a product's low-stock alert level, which only the store's
team sees: a tier A write, with an id field, free text and a nested
object, that every part of the registry, the schema and the endpoints can
be checked against. ``SET_ALERT_LEVEL_LIVE`` is the same write declared
tier B, so a person has to confirm it: it names the level it would
overwrite as its ``current_state``.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any
from unittest import mock

from rest_framework import serializers

from agent.actions.registry import Action
from agent.enum import Tier
from agent.staff import (
    STAFF_SCOPE_DISPLAY,
    STAFF_SCOPE_PERMISSIONS,
    STAFF_WRITE_SCOPES,
    WriteScope,
)
from product.models.product import COST_PRICE_PERMISSION, Product

TEST_SCOPE = "admin:test:write"
TEST_SCOPE_PERMISSION = "texts.change_textoverride"
TEST_SCOPE_AREA = WriteScope(frozenset({"product", "texts"}), Tier.C)
NOTE_MAX_LENGTH = 200


@contextmanager
def with_test_scope() -> Generator[None]:
    """``TEST_SCOPE`` in every scope table, as an area's own would be."""
    with (
        mock.patch.dict(
            STAFF_SCOPE_PERMISSIONS, {TEST_SCOPE: TEST_SCOPE_PERMISSION}
        ),
        mock.patch.dict(STAFF_SCOPE_DISPLAY, {TEST_SCOPE: "Test writes"}),
        mock.patch.dict(STAFF_WRITE_SCOPES, {TEST_SCOPE: TEST_SCOPE_AREA}),
    ):
        yield


class AlertWindowSerializer(serializers.Serializer):
    starts_at = serializers.DateTimeField(help_text="When the level applies.")
    reason_code = serializers.ChoiceField(
        choices=[("season", "Season"), ("promotion", "Promotion")]
    )


class SetAlertLevelInputSerializer(serializers.Serializer):
    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all())
    level = serializers.IntegerField(min_value=0)
    staff_note = serializers.CharField(
        required=False, max_length=NOTE_MAX_LENGTH
    )
    alert_window = AlertWindowSerializer(required=False)


class SetAlertLevelOutputSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    low_stock_threshold = serializers.IntegerField()


def set_alert_level(user: Any, data: dict[str, Any]) -> Product:
    product = data["product"]
    product.low_stock_threshold = data["level"]
    product.save(update_fields=["low_stock_threshold"])
    return product


SET_ALERT_LEVEL = Action(
    name="set_alert_level",
    title="Set a product's low-stock alert level",
    description="Sets the stock level at which the team is alerted.",
    scope=TEST_SCOPE,
    permission="product.change_product",
    tier=Tier.A,
    input_serializer=SetAlertLevelInputSerializer,
    output_serializer=SetAlertLevelOutputSerializer,
    run=set_alert_level,
    # It overwrites the level there was, and setting the same level again
    # changes nothing.
    destructive_hint=True,
    idempotent_hint=True,
    audit_fields=("product",),
)

#: In the scope's area, and the store owner's alone
#: (``tenant.role_scopes.OWNER_ONLY_PERMISSIONS``).
OWNER_ONLY_PERMISSION = COST_PRICE_PERMISSION


def declared(**changes: Any) -> Action:
    """``SET_ALERT_LEVEL`` with *changes*."""
    return replace(SET_ALERT_LEVEL, **changes)


def alert_level_now(user: Any, data: dict[str, Any]) -> dict[str, Any]:
    """The level ``set_alert_level`` would overwrite, locked."""
    product = Product.objects.select_for_update().get(pk=data["product"].pk)
    return {"level": product.low_stock_threshold}


#: The same write, proposed for a person to confirm.
SET_ALERT_LEVEL_LIVE = declared(
    name="set_alert_level_live",
    tier=Tier.B,
    current_state=alert_level_now,
)
