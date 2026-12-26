"""List filters shared across admins.

``NumberRangeListFilter`` turns ``?<parameter>_from=`` and
``?<parameter>_to=`` into ``<parameter>__gte``/``__lte`` on the queryset
and reads its bounds the way every form of the admin does, so a range over
a value every row carries (an annotation the admin's ``get_queryset``
always adds) needs nothing but a ``title`` and a ``parameter_name`` (and
``whole_numbers = True`` for counts). ``AnnotatedRangeFilter`` is for a
value that must be annotated first.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from django import forms
from django.contrib import messages
from django.contrib.admin.views.main import ChangeList
from django.db.models import (
    Case,
    Count,
    IntegerField,
    Model,
    QuerySet,
    Value,
    When,
)
from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from parler.models import TranslatableModel
from unfold.contrib.filters.admin import (
    DropdownFilter,
    RangeNumericFilter,
    RangeNumericListFilter,
)
from unfold.contrib.filters.admin import (
    RelatedDropdownFilter as UnfoldRelatedDropdownFilter,
)
from unfold.contrib.filters.admin.mixins import RangeNumericMixin
from unfold.contrib.filters.forms import RangeNumericForm

from core.forms.numbers import NumberBox, TypedDecimalField, TypedIntegerField
from order.checkout.attribution import KNOWN_SOURCES, source_label

ACQUISITION_SOURCE_MAX_CHOICES = 30
"""How many sources an acquisition filter offers: an unrecognised
``utm_source`` is stored as the shopper typed it, so the distinct values
are unbounded and the dropdown must not follow them."""


class RelatedDropdownFilter(UnfoldRelatedDropdownFilter):
    """Unfold's related dropdown, with the options' translations prefetched.

    Django builds the choices as ``str(row)`` for every row of the related
    model, and a translated row's ``__str__`` reads its translation: one
    query per option once parler's cache is off. Every admin imports this
    one instead of Unfold's, so none of them pays it.
    """

    def field_choices(self, field, request, model_admin):
        related = field.remote_field.model
        queryset = related._default_manager.complex_filter(
            field.get_limit_choices_to()
        )
        if issubclass(related, TranslatableModel):
            queryset = queryset.prefetch_related("translations")
        ordering = self.field_admin_ordering(field, request, model_admin)
        if ordering:
            queryset = queryset.order_by(*ordering)
        attname = (
            field.remote_field.get_related_field().attname
            if hasattr(field.remote_field, "get_related_field")
            else "pk"
        )
        return [(getattr(row, attname), str(row)) for row in queryset]


class NumberRangeForm(RangeNumericForm):
    """Unfold's two boxes, reading a number as every form of the admin does."""

    def __init__(
        self,
        name: str,
        *args: Any,
        whole: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(name, *args, **kwargs)
        field_class: type[forms.Field] = (
            TypedIntegerField if whole else TypedDecimalField
        )
        attrs = {"inputmode": "numeric"} if whole else {}
        for end, placeholder in (("from", _("From")), ("to", _("To"))):
            self.fields[f"{name}_{end}"] = field_class(
                label="",
                required=False,
                widget=NumberBox(attrs={**attrs, "placeholder": placeholder}),
            )


class TypedRangeMixin(RangeNumericMixin):
    """A from/to range whose bounds are typed as prices are (24,90 or 24.90).

    A bound nobody can read shows no row, and says why. Unfold drops it and
    shows the whole list, which is also what a bulk action then runs on.
    """

    whole_numbers = False

    def is_whole(self) -> bool:
        return self.whole_numbers

    def init_used_parameters(self, params: dict[str, Any]) -> None:
        super().init_used_parameters(params)
        self.bounds = NumberRangeForm(
            name=self.parameter_name or "",
            data=self.used_parameters,
            whole=self.is_whole(),
        )
        for problems in self.bounds.errors.values():
            messages.error(
                self.request,
                f"{self.title}: {' '.join(map(str, problems))}",
                fail_silently=True,
            )

    def queryset(self, request: HttpRequest, queryset: QuerySet) -> QuerySet:
        if not self.bounds.is_valid():
            return queryset.none()
        for end, lookup in (("from", "gte"), ("to", "lte")):
            bound = self.bounds.cleaned_data[f"{self.parameter_name}_{end}"]
            if bound is not None:
                queryset = queryset.filter(
                    **{f"{self.parameter_name}__{lookup}": bound}
                )
        return queryset

    def choices(self, changelist: ChangeList) -> Iterator:
        yield {
            "request": self.request,
            "parameter_name": self.parameter_name,
            "form": self.bounds,
        }


class NumberRangeFilter(TypedRangeMixin, RangeNumericFilter):
    """A from/to range over a number column."""

    def is_whole(self) -> bool:
        return isinstance(self.field, IntegerField)


class NumberRangeListFilter(TypedRangeMixin, RangeNumericListFilter):
    """A from/to range over an already-annotated number."""


class AnnotatedRangeFilter(NumberRangeListFilter):
    """A from/to range over a value annotated only when the filter is used.

    Django runs every list filter's ``queryset()`` on every changelist
    load. Annotating unconditionally put a JOIN + GROUP BY on the main
    fetch of every page: the blog-post changelist went from ~80 to over
    1000 queries, and the product one spent ~2s on it. ``annotate()``
    must add an annotation named ``parameter_name``.
    """

    def annotate(self, queryset: QuerySet) -> QuerySet:
        raise NotImplementedError

    def queryset(self, request, queryset):
        bounds = (
            self.used_parameters.get(f"{self.parameter_name}_{end}")
            for end in ("from", "to")
        )
        if all(value in (None, "") for value in bounds):
            return queryset
        return super().queryset(request, self.annotate(queryset))


class LikesCountFilter(AnnotatedRangeFilter):
    """For querysets with ``with_likes_count()`` (products, blog posts)."""

    title = _("Likes")
    parameter_name = "likes_count"
    whole_numbers = True

    def annotate(self, queryset):
        return queryset.with_likes_count()


class AcquisitionSourceFilter(DropdownFilter):
    """The channels shoppers were actually attributed to, by name.

    One filter for every list that shows where a shopper came from: a
    subclass names the table holding the sources (``model``), its two
    columns and the ``lookup`` that reaches the source from the
    changelist's own model. Direct visits have no source (an empty
    value would read as "All"), so they are reached through the
    source-type filter instead.

    The dropdown is bounded (``ACQUISITION_SOURCE_MAX_CHOICES``, one
    aggregated query): the registry's known channels first, then the
    most frequent of the rest. A source cut off here is still reachable
    through the URL parameter, and its type through the type filter.
    """

    title = _("Order source")
    parameter_name = "order_source"
    model: type[Model]
    source_field = "source"
    type_field = "source_type"
    lookup = "attribution__source"

    def lookups(self, request, model_admin):
        known = [known.key for known in KNOWN_SOURCES]
        labels = {}
        for source, source_type in (
            self.model.objects.exclude(**{self.source_field: ""})
            .values(self.source_field, self.type_field)
            .annotate(
                rows=Count("pk"),
                is_known=Case(
                    When(**{f"{self.source_field}__in": known}, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                ),
            )
            .order_by("is_known", "-rows", self.source_field, self.type_field)
            .values_list(self.source_field, self.type_field)[
                :ACQUISITION_SOURCE_MAX_CHOICES
            ]
        ):
            labels.setdefault(source, source_label(source, source_type))
        return sorted(labels.items(), key=lambda item: str(item[1]).lower())

    def queryset(self, request, queryset):
        if not self.value():
            return queryset
        return queryset.filter(**{self.lookup: self.value()})
