"""Actions declared for the tests of ``agent.actions``.

No action ships before the first area's (django#988), so the tests
declare their own: a tier A write on an existing model, with an id field,
free text and a nested object, which every part of the registry, the
schema and the endpoints can be checked against.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from rest_framework import serializers

from agent.actions.registry import Action
from agent.enum import Tier
from agent.staff import SCOPE_STAFF_BUILDER_WRITE
from product.models.product import Product

#: The one write scope there is today; its permission is
#: ``builder.change_builderdocument``, which a STAFF role lacks.
WRITE_SCOPE = SCOPE_STAFF_BUILDER_WRITE
NOTE_MAX_LENGTH = 200


class RestockWindowSerializer(serializers.Serializer):
    starts_at = serializers.DateTimeField(help_text="When the stock lands.")
    reason_code = serializers.ChoiceField(
        choices=[("delivery", "Delivery"), ("return", "Return")]
    )


class SetStockInputSerializer(serializers.Serializer):
    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all())
    new_stock = serializers.IntegerField(min_value=0)
    staff_note = serializers.CharField(
        required=False, max_length=NOTE_MAX_LENGTH
    )
    restock_window = RestockWindowSerializer(required=False)


class SetStockOutputSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    stock = serializers.IntegerField()


def set_stock(user: Any, data: dict[str, Any]) -> Product:
    product = data["product"]
    product.stock = data["new_stock"]
    product.save(update_fields=["stock"])
    return product


SET_STOCK = Action(
    name="set_stock",
    title="Set a product's stock",
    description="Sets how many of a product are in stock.",
    scope=WRITE_SCOPE,
    permission="product.change_product",
    tier=Tier.A,
    input_serializer=SetStockInputSerializer,
    output_serializer=SetStockOutputSerializer,
    run=set_stock,
    audit_fields=("product",),
)


def declared(**changes: Any) -> Action:
    """``SET_STOCK`` with *changes*."""
    return replace(SET_STOCK, **changes)
