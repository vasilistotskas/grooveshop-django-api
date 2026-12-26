"""What in the store uses a row: whatever points at it that is not its own."""

from __future__ import annotations

from collections.abc import Collection, Mapping

from django.db import models
from django.db.models import Q
from django.db.models.deletion import DO_NOTHING
from django.utils.translation import gettext

#: What is a row's own, or only counts it: it goes with the row. Anything
#: else that points at it is a use, also what a later release adds.
_OWN = frozenset(
    {
        "product.producttranslation.master",
        "product.producthighlight.product",
        "product.productattribute.product",
        "product.productpricespell.product",
        "product.productofferspell.product",
        # Read by itself: a movement that is not the import's is a use.
        "order.stocklog.product",
        "recommendation.recommendationcandidate.product",
        "recommendation.recommendationcandidate.candidate",
        "recommendation.recommendationevent.product",
        "recommendation.recommendationevent.seed",
        "product.productcategorytranslation.master",
        "product.attributetranslation.master",
        "product.attributevaluetranslation.master",
        "product.productvariantgrouptranslation.master",
        "tag.tagtranslation.master",
    }
)


def used(
    model: type[models.Model],
    ids: Collection[int],
    *,
    but: Mapping[str, Q | None] | None = None,
) -> dict[int, str]:
    """Those of *ids* that something points at, with what the first such
    thing is called. *but* leaves out some of the rows of a relation, or all
    of them (``None``), by the model and the field that point."""
    found: dict[int, str] = {}
    for relation in model._meta.get_fields(include_hidden=True):
        if (
            not isinstance(relation, models.ManyToOneRel)
            or relation.on_delete is DO_NOTHING
        ):
            # A many-to-many is there as the rows of its own table, and a
            # history row points at what may be gone.
            continue
        by = relation.related_model
        name = f"{by._meta.label_lower}.{relation.field.name}"
        left_out = (but or {}).get(name, Q())
        if name in _OWN or left_out is None:
            continue
        rows = by._base_manager.filter(**{f"{relation.field.name}__in": ids})
        if left_out:
            rows = rows.exclude(left_out)
        many = by._meta.auto_created
        owner = many if isinstance(many, type) else by
        for pk in rows.values_list(
            relation.field.attname, flat=True
        ).distinct():
            found.setdefault(pk, str(owner._meta.verbose_name_plural))
    return found


def in_use(what: str) -> str:
    return gettext("It is in use: %(what)s.") % {"what": what}
