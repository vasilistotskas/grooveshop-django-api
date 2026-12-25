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

Not covered: the reverse side of the M2M (``product.promotions.add``);
the nightly Meilisearch sync repairs it.
"""

from __future__ import annotations

from django.db.models import Count
from django.db.models.signals import (
    m2m_changed,
    post_delete,
    post_save,
    pre_delete,
    pre_save,
)
from django.dispatch import receiver

from order.closed_unpaid import closed_unpaid_q
from order.signals import order_canceled
from promotion.enum import TargetScope
from promotion.managers.redemption import counted_redemption_q
from promotion.models import Promotion, PromotionRedemption
from promotion.offer_sync import queue_refresh
from promotion.offers import any_order_wide, scope_product_ids
from tenant.permissions import IsPromotionsRuntimeEnabled
from tenant.switches import on_switch_change

_SCOPE_THROUGHS = (
    Promotion.products.through,
    Promotion.categories.through,
    Promotion.excluded_products.through,
    Promotion.excluded_categories.through,
)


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
    queue_refresh(
        product_ids=scope_product_ids([instance.pk]),
        whole_catalogue=instance.target_scope == TargetScope.ORDER,
    )


def reindex_offer_on_scope_change(sender, instance, action, reverse, **kwargs):
    if reverse:
        return
    if action in {"pre_remove", "pre_clear"}:
        queue_refresh(product_ids=scope_product_ids([instance.pk]))
    elif action in {"post_add", "post_remove", "post_clear"}:
        queue_refresh(promotion_ids=[instance.pk])


for _through in _SCOPE_THROUGHS:
    m2m_changed.connect(
        reindex_offer_on_scope_change,
        sender=_through,
        dispatch_uid=f"promotion.reindex_offer_on_scope.{_through.__name__}",
    )


def _listing_may_have_changed(promotion_id: int, *, created: bool) -> bool:
    """Whether a redemption made (*created*) or given back can have moved
    the promotion across its total limit.

    ``publicly_listable`` stops advertising a promotion once redemptions
    reach ``usage_limit_total``. A redemption is made under the promotion's
    row lock, so the one that reaches the limit sees itself do it. Uses are
    given back (the row deleted, its unpaid order canceled) with no lock,
    several at once: each may see the others' too, and none the count just
    below the limit. So any of them that finds the promotion below its
    limit refreshes it, which changes nothing when it was below already.
    """
    row = (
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
    if row is None:
        return False
    limit, used = row
    return used >= limit if created else used < limit


@receiver(
    post_save,
    sender=PromotionRedemption,
    dispatch_uid="promotion.reindex_offer_on_redemption",
)
def reindex_offer_on_redemption(sender, instance, created, raw=False, **kwargs):
    if raw or not created:
        return
    if _listing_may_have_changed(instance.promotion_id, created=True):
        queue_refresh(promotion_ids=[instance.promotion_id])


@receiver(
    post_delete,
    sender=PromotionRedemption,
    dispatch_uid="promotion.reindex_offer_on_redemption_delete",
)
def reindex_offer_on_redemption_delete(sender, instance, **kwargs):
    if _listing_may_have_changed(instance.promotion_id, created=False):
        queue_refresh(promotion_ids=[instance.promotion_id])


@receiver(
    order_canceled, dispatch_uid="promotion.reindex_offer_on_order_canceled"
)
def reindex_offer_on_order_canceled(sender, order, **kwargs):
    """An unpaid order gives the uses it took back when it is canceled."""
    for promotion_id in (
        PromotionRedemption.objects.filter(order=order)
        .filter(closed_unpaid_q("order__"))
        .values_list("promotion_id", flat=True)
    ):
        if _listing_may_have_changed(promotion_id, created=False):
            queue_refresh(promotion_ids=[promotion_id])


# Switching promotions off or on moves every promoted price at once, so it
# re-runs the store's whole price sweep now rather than at 03:00, which
# left lists and search showing promotion prices the cart no longer
# honoured for up to a day.
on_switch_change(
    setting_keys=(IsPromotionsRuntimeEnabled.setting_key,),
    plan_flags=("promotions_enabled",),
    task="product.tasks.reevaluate_price_episodes",
)
