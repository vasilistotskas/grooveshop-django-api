from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from product.models.product import Product


class ViewContentRequestSerializer(serializers.Serializer):
    product_id = serializers.PrimaryKeyRelatedField(
        source="product",
        queryset=Product.objects.active(),
        help_text=_("The product whose page the visitor opened."),
    )
