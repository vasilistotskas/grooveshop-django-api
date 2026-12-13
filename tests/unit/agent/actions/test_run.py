"""``agent.actions.run.input_ids``: the ids an action's input named, as
JSON, by audit field."""

from __future__ import annotations

from rest_framework import serializers

from agent.actions.run import input_ids
from product.models.product import Product
from tests.utils.agent_actions import declared


class Listed(serializers.Serializer):
    products = serializers.ListField(
        child=serializers.PrimaryKeyRelatedField(
            queryset=Product.objects.all()
        ),
        max_length=5,
    )


def test_a_list_of_related_objects_is_recorded_as_their_ids():
    action = declared(input_serializer=Listed, audit_fields=("products",))

    ids = input_ids(action, {"products": [Product(pk=3), Product(pk=4)]})

    assert ids == {"products": [3, 4]}
