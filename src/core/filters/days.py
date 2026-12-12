"""A look-back window in whole days, as a query filter."""

from django import forms
from django.conf import settings
from django_filters import rest_framework as filters


class DaysFilter(filters.NumberFilter):
    """A window of whole days, from 0 up to ``MAX_WINDOW_DAYS``: a value
    that is no whole number or lies outside it is a 400, so the date it
    reaches back to always exists (``timedelta`` and the datetime refuse
    one that does not, and a ``NumberFilter`` hands over a ``Decimal``).

    drf-spectacular types a ``NumberFilter`` as any number and never reads
    its ``field_class``: the method that applies the window declares
    ``value: int``, which it does read and which keeps the filter's help
    text (a ``@extend_schema_field`` override drops it). The bounds are not
    in the schema: ``postprocess_schema_parameters_to_accept_strings``
    rewrites every integer parameter without them."""

    field_class = forms.IntegerField

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("min_value", 0)
        kwargs.setdefault("max_value", settings.MAX_WINDOW_DAYS)
        super().__init__(*args, **kwargs)
