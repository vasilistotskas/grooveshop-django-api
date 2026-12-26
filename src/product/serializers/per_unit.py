from rest_framework import serializers

from product.enum.unit import NetQuantityUnit, ReferenceUnit

#: The digits of the dearest price for the least quantity.
_DIGITS = 18


class PricePerUnitSerializer(serializers.Serializer):
    """The price of one kilogram, litre, metre, wash, dose or piece, with VAT, for
    the price it stands beside (Directive 98/6/EC).

    ``priorAmount`` is the same for ``priorPrice`` and null without one:
    a reduction shows both. ``quantity`` and ``unit`` are the net quantity
    of the pack.
    """

    amount = serializers.DecimalField(max_digits=_DIGITS, decimal_places=2)
    prior_amount = serializers.DecimalField(
        max_digits=_DIGITS, decimal_places=2, allow_null=True
    )
    per = serializers.ChoiceField(choices=ReferenceUnit.choices)
    quantity = serializers.DecimalField(max_digits=9, decimal_places=3)
    unit = serializers.ChoiceField(choices=NetQuantityUnit.choices)
