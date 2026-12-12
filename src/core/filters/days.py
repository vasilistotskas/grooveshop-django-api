"""A look-back window in whole days, as a query filter."""

from django import forms
from django.conf import settings
from django_filters import rest_framework as filters


class DaysFilter(filters.NumberFilter):
    """A window of whole days, from 0 up to ``MAX_WINDOW_DAYS``: a value
    that is no whole number or lies outside it is a 400, so the date it
    reaches back to always exists (``timedelta`` and the datetime refuse
    one that does not, and a ``NumberFilter`` hands over a ``Decimal``)."""

    field_class = forms.IntegerField

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("min_value", 0)
        kwargs.setdefault("max_value", settings.MAX_WINDOW_DAYS)
        super().__init__(*args, **kwargs)
