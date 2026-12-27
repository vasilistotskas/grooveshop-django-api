"""Bulk admin edits that still go through ``save``."""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.db.models import QuerySet

from core.models import lock_ordering_before


def update_each(queryset: QuerySet, **values: Any) -> int:
    """Set *values* on every row of *queryset* through ``save``.

    ``queryset.update`` is one UPDATE statement: it emits no ``post_save``,
    so the storefront cache purge (``core.cache.invalidation``), the
    Meilisearch reindex, the price refresh a promotion queues and the
    simple-history row all stayed behind, and the storefront served the old
    state until its TTL. Saving each row sends the signals the single-row
    admin edit sends.

    Rows already holding every value are skipped and not counted, so a
    repeated action neither purges nor writes history. Rows are saved in pk
    order, inside one transaction, so the purge is queued once on commit and
    two bulk edits (or a checkout) over shared rows lock in the same order.
    Every row is locked before any is read: the history row of a save copies
    the whole object, so one read before a sale would put the stock of then
    in the history, and in the stock log the difference as an edit by hand.
    Returns the number of rows changed.
    """
    # ``auto_now`` fields (``updated_at``) are written only when named in
    # ``update_fields``: without them a bulk publish left the row's
    # modification time behind, and with it the sitemap's lastmod and the
    # feed's ``atom:updated``.
    fields = list(values) + [
        field.name
        for field in queryset.model._meta.concrete_fields
        if getattr(field, "auto_now", False) and field.name not in values
    ]
    changed = 0
    with transaction.atomic():
        # On the table alone: the list's queryset may join or group.
        rows = queryset.model._base_manager.filter(pk__in=queryset.values("pk"))
        lock_ordering_before(rows)
        list(
            rows.select_for_update(no_key=True)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        for obj in queryset.exclude(**values).order_by("pk"):
            for name, value in values.items():
                setattr(obj, name, value)
            obj.save(update_fields=fields)
            changed += 1
    return changed
