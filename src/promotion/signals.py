"""Refresh ``on_offer`` and promotion prices when a promotion changes.

Everything routes through ``promotion.offer_sync.queue_refresh``, which
coalesces: an admin save that touches the row and four M2M sets fires
five signals and runs one refresh (price records, then the index).

Two kinds of mark, because a removed scope cannot be recomputed after
the fact. A change that leaves the new scope readable records the
promotion id (the task resolves its products later). A change that
destroys the old scope — deleting the promotion, removing or clearing
members — records the product ids NOW, while the rows still exist. The old
scope of a promotion on the whole order is every product: deleting it, or
moving it to products or categories, marks the whole catalogue.

Switching promotions off or on (the merchant's ``PROMOTIONS_ENABLED``, or
the plan's ``promotions_enabled``) moves every promoted price at once, so
it re-runs the store's whole price sweep instead.

A code everybody may be shown is a price everybody is offered, so the
promotion's products are refreshed too when a code starts or stops being one
(``PromotionCodeQuerySet.publishable``): saved, deleted, or its uses at the
limit or below it again. A personal or single-use code never is.

A list of a promotion is part of what it offers, so changing one, from
either side of the relation, moves the promotion's ``updated_at`` like a save
does. This lets ``promotion.offer_periods.record_offer_periods`` detect a
list change while it reads the terms of a promotion.

What a promotion on categories covers also changes with the tree: a
category moved under another parent, or deleted, refreshes the products
of its branch.
"""

from __future__ import annotations

from functools import partial

from django.db import transaction
from django.db.models import Count
from django.db.models.signals import (
    m2m_changed,
    post_delete,
    post_save,
    pre_delete,
    pre_save,
)
from django.dispatch import receiver
from django.utils import timezone

from order.closed_unpaid import closed_unpaid_q
from order.signals import order_canceled, order_sale_restored
from product.models.category import ProductCategory
from product.models.product import Product
from promotion.enum import TargetScope
from promotion.managers.code import publishable_code_q
from promotion.managers.redemption import counted_redemption_q
from promotion.models import Promotion, PromotionCode, PromotionRedemption
from promotion.offer_sync import (
    announce_listing_change,
    note_offers,
    queue_code_refresh,
    queue_limit_refresh,
    queue_refresh,
)
from promotion.offers import any_order_wide, scope_product_ids
from tenant.permissions import IsPromotionsRuntimeEnabled
from tenant.switches import on_switch_change

#: The table of each list of a promotion, and its column for what is listed.
_REVERSE_COLUMN = {
    descriptor.through: descriptor.field.m2m_reverse_name()
    for descriptor in (
        Promotion.products,
        Promotion.categories,
        Promotion.excluded_products,
        Promotion.excluded_categories,
    )
}


@receiver(
    post_save,
    sender=Promotion,
    dispatch_uid="promotion.reindex_offer_on_save",
)
def reindex_offer_on_promotion_save(sender, instance, raw=False, **kwargs):
    if raw:
        return
    queue_refresh(promotion_ids=[instance.pk])


@receiver(
    pre_save,
    sender=Promotion,
    dispatch_uid="promotion.reprice_catalogue_on_scope_left",
)
def reprice_catalogue_on_scope_left(sender, instance, raw=False, **kwargs):
    if raw or instance.pk is None:
        return
    if instance.target_scope != TargetScope.ORDER:
        queue_refresh(whole_catalogue=any_order_wide([instance.pk]))


@receiver(
    pre_delete,
    sender=Promotion,
    dispatch_uid="promotion.reindex_offer_on_delete",
)
def reindex_offer_on_promotion_delete(sender, instance, **kwargs):
    # Of one that names no product, no mark is left to say it.
    note_offers()
    queue_refresh(
        product_ids=scope_product_ids([instance.pk]),
        whole_catalogue=instance.target_scope == TargetScope.ORDER,
    )


def reindex_offer_on_scope_change(
    sender, instance, action, reverse, pk_set, **kwargs
):
    """``pk_set`` is what was added or removed: the promotions themselves
    from the reverse side (``product.promotions.add``). A clear names none,
    so from that side it is handled before, while the rows exist."""
    if pk_set is not None and not pk_set:
        # Everything named was there already, or was not.
        return
    if not reverse:
        ids = [instance.pk]
    elif pk_set is not None:
        ids = list(pk_set)
    elif action == "pre_clear":
        ids = list(
            sender.objects.filter(
                **{_REVERSE_COLUMN[sender]: instance.pk}
            ).values_list("promotion_id", flat=True)
        )
    else:
        return
    if action in {"pre_remove", "pre_clear"}:
        queue_refresh(product_ids=scope_product_ids(ids))
    if action in {"post_add", "post_remove", "post_clear"} or (
        reverse and action == "pre_clear"
    ):
        Promotion.objects.filter(pk__in=ids).update(updated_at=timezone.now())
        queue_refresh(promotion_ids=ids)


for _through in _REVERSE_COLUMN:
    m2m_changed.connect(
        reindex_offer_on_scope_change,
        sender=_through,
        dispatch_uid=f"promotion.reindex_offer_on_scope.{_through.__name__}",
    )


def _refresh_branch(category: ProductCategory) -> None:
    """Refresh the products of *category* and below, where a promotion can
    cover or leave out one of them by category."""
    if not any(
        through.objects.exists()
        for through in (
            Promotion.categories.through,
            Promotion.excluded_categories.through,
        )
    ):
        return
    # Without products too: the next one put there is covered or left out.
    note_offers()
    queue_refresh(
        product_ids=Product._base_manager.filter(
            category__in=category.get_descendants(include_self=True)
        ).values_list("pk", flat=True)
    )


@receiver(
    pre_save,
    sender=ProductCategory,
    dispatch_uid="promotion.remember_category_parent",
)
def remember_category_parent(sender, instance, raw=False, **kwargs):
    # mptt has moved the tree's rows by now, the parent only on the instance.
    instance._promotion_moved = (
        not raw
        and instance.pk is not None
        and sender.objects.filter(pk=instance.pk)
        .exclude(parent_id=instance.parent_id)
        .exists()
    )


@receiver(
    post_save,
    sender=ProductCategory,
    dispatch_uid="promotion.refresh_moved_category",
)
def refresh_moved_category(
    sender, instance, created=False, raw=False, **kwargs
):
    if instance._promotion_moved or (created and not raw):
        _refresh_branch(instance)


@receiver(
    pre_delete,
    sender=ProductCategory,
    dispatch_uid="promotion.refresh_deleted_category",
)
def refresh_deleted_category(sender, instance, **kwargs):
    """Its products are read while they have the category: the delete empties
    it with one UPDATE. Those of a promotion's list go with it too."""
    _refresh_branch(instance)


def _published_in(code_id: int | None) -> int | None:
    """The promotion of a code shoppers may be shown now, else ``None``: also
    of one not saved yet, which nobody was shown."""
    if code_id is None:
        return None
    return (
        PromotionCode.objects.publishable()
        .filter(pk=code_id)
        .values_list("promotion_id", flat=True)
        .first()
    )


@receiver(
    pre_save,
    sender=PromotionCode,
    dispatch_uid="promotion.remember_published_code",
)
def remember_published_code(sender, instance, raw=False, **kwargs):
    instance._was_published_in = None if raw else _published_in(instance.pk)


@receiver(
    post_save,
    sender=PromotionCode,
    dispatch_uid="promotion.reprice_on_code_save",
)
def reprice_on_code_save(sender, instance, raw=False, **kwargs):
    if raw:
        return
    before, now = instance._was_published_in, _published_in(instance.pk)
    if before != now:
        queue_code_refresh(
            [pk for pk in (before, now) if pk is not None],
            code_ids=[instance.pk],
        )


@receiver(
    pre_delete,
    sender=PromotionCode,
    dispatch_uid="promotion.remember_deleted_code",
)
def remember_deleted_code(sender, instance, origin, **kwargs):
    # A promotion deleted with its codes marks its products itself.
    alone = getattr(origin, "model", type(origin)) is PromotionCode
    instance._was_published_in = _published_in(instance.pk) if alone else None


@receiver(
    post_delete,
    sender=PromotionCode,
    dispatch_uid="promotion.reprice_on_code_delete",
)
def reprice_on_code_delete(sender, instance, **kwargs):
    """After the delete: of several deleted together, each would find the
    others still there before it."""
    if instance._was_published_in is not None:
        queue_code_refresh([instance._was_published_in], code_ids=[instance.pk])


def _limit_and_uses(promotion_id: int) -> tuple[int, int] | None:
    """The promotion's total usage limit and the uses it counts, or ``None``
    without a limit. ``publicly_listable`` stops advertising a promotion once
    the uses reach the limit."""
    return (
        Promotion.objects.filter(
            pk=promotion_id, usage_limit_total__isnull=False
        )
        .annotate(
            used=Count(
                "redemptions",
                filter=counted_redemption_q("redemptions__"),
                distinct=True,
            )
        )
        .values_list("usage_limit_total", "used")
        .first()
    )


def _had_reached(promotion_id: int, limit: int, used: int, order) -> bool:
    """Whether the promotion was at its limit when *order* gave its use back,
    or has been since.

    Every use there was at any moment from that cancel on is still counted
    now, or was given back at the cancel or after it. So together they are at
    least the most there were, never less, however late this runs and whatever
    was used meanwhile. Of several orders canceled at once the first one
    counts them all. A use given back before it is no part of this.
    """
    given_back = PromotionRedemption.objects.filter(
        closed_unpaid_q("order__"),
        promotion_id=promotion_id,
        order__status_updated_at__gte=order.status_updated_at,
    )
    return used + given_back.count() >= limit


def _code_limit_and_uses(code_id: int | None) -> tuple[int, int] | None:
    """The code's usage limit and the uses it counts, or ``None`` when the
    redemption has no code, the code is not publicly advertisable, or it has
    no limit."""
    if code_id is None:
        return None
    return (
        PromotionCode.objects.filter(
            publishable_code_q(), pk=code_id, usage_limit__isnull=False
        )
        .annotate(
            used=Count(
                "redemptions",
                filter=counted_redemption_q("redemptions__"),
                distinct=True,
            )
        )
        .values_list("usage_limit", "used")
        .first()
    )


def _code_had_reached(code_id: int, limit: int, used: int, order) -> bool:
    """Whether the code was at its limit when *order* gave its use back,
    or has been since."""
    given_back = PromotionRedemption.objects.filter(
        closed_unpaid_q("order__"),
        code_id=code_id,
        order__status_updated_at__gte=order.status_updated_at,
    )
    return used + given_back.count() >= limit


@receiver(
    post_save,
    sender=PromotionRedemption,
    dispatch_uid="promotion.reindex_offer_on_redemption",
)
def reindex_offer_on_redemption(sender, instance, created, raw=False, **kwargs):
    if raw or not created:
        return
    # Made under the promotion's row lock: the use that reaches the limit
    # sees itself do it.
    _refresh_if_reached(instance.promotion_id, instance.code_id)


def _refresh_if_reached(promotion_id: int, code_id: int | None) -> None:
    """A use of the promotion counts from now on: refresh what shows the offer
    when it, or its code, is at its limit."""
    total = _limit_and_uses(promotion_id)
    if total is not None and total[1] >= total[0]:
        queue_limit_refresh(promotion_id)
    elif (
        code_id is not None
        and (code := _code_limit_and_uses(code_id)) is not None
        and code[1] >= code[0]
    ):
        queue_code_refresh([promotion_id], code_ids=[code_id])
    else:
        return
    announce_listing_change([promotion_id])


@receiver(
    order_sale_restored,
    dispatch_uid="promotion.reindex_offer_on_order_sale_restored",
)
def reindex_offer_on_order_sale_restored(sender, order, **kwargs):
    """The uses a canceled order had given back count again, now that its
    customer turned out to have kept the goods. Counted after the commit: of
    two sales put back at once neither sees the other's use before it, and the
    one that commits last sees both. The promotion's row lock, which the
    checkout counts under, would be taken here after the products', the other
    way round."""
    for promotion_id, code_id in PromotionRedemption.objects.filter(
        order=order
    ).values_list("promotion_id", "code_id"):
        transaction.on_commit(
            partial(_refresh_if_reached, promotion_id, code_id), robust=True
        )


@receiver(
    post_delete,
    sender=PromotionRedemption,
    dispatch_uid="promotion.reindex_offer_on_redemption_delete",
)
def reindex_offer_on_redemption_delete(sender, instance, **kwargs):
    """Only staff delete one, by hand. The row is gone, so what the count was
    is not known: any below the limit is taken for the one that freed it."""
    total = _limit_and_uses(instance.promotion_id)
    total_freed = total is not None and total[1] < total[0]
    if total_freed:
        queue_limit_refresh(instance.promotion_id)
    code_freed = False
    if not total_freed:
        code = _code_limit_and_uses(instance.code_id)
        code_freed = code is not None and code[1] < code[0]
    if code_freed:
        queue_code_refresh([instance.promotion_id], code_ids=[instance.code_id])
    if total_freed or code_freed:
        announce_listing_change([instance.promotion_id])


@receiver(
    order_canceled, dispatch_uid="promotion.reindex_offer_on_order_canceled"
)
def reindex_offer_on_order_canceled(sender, order, **kwargs):
    """An unpaid order gives the uses it took back when it is canceled, with
    no lock and several at once: each may see the others' too, and none the
    count just below the limit. So any that finds the promotion below its
    limit refreshes the index, which changes nothing when it was below
    already. A purge does cost: it is asked for only where the limit (the
    promotion's total or the code's own) had been reached."""
    for promotion_id, code_id in (
        PromotionRedemption.objects.filter(order=order)
        .filter(closed_unpaid_q("order__"))
        .values_list("promotion_id", "code_id")
    ):
        purge = False
        total = _limit_and_uses(promotion_id)
        if total is not None and total[1] < total[0]:
            queue_limit_refresh(promotion_id)
            if _had_reached(promotion_id, *total, order):
                purge = True
        if not purge and code_id is not None:
            code = _code_limit_and_uses(code_id)
            if (
                code is not None
                and code[1] < code[0]
                and _code_had_reached(code_id, *code, order)
            ):
                queue_code_refresh([promotion_id], code_ids=[code_id])
                purge = True
        if purge:
            announce_listing_change([promotion_id])


# Switching promotions off or on moves every promoted price at once, so it
# re-runs the store's whole price sweep now rather than at 03:00, which
# left lists and search showing promotion prices the cart no longer
# honoured for up to a day.
on_switch_change(
    setting_keys=(IsPromotionsRuntimeEnabled.setting_key,),
    plan_flags=("promotions_enabled",),
    task="product.tasks.reevaluate_price_episodes",
    noted_by=note_offers,
)
