from __future__ import annotations

from datetime import timedelta
from typing import Self

from django.db import models
from django.db.models import Count, Exists, OuterRef, Prefetch, Q
from django.utils import timezone

from admin.bulk import update_each
from core.managers import (
    TranslatableOptimizedManager,
    TranslatableOptimizedQuerySet,
)
from order.enum.status import OrderStatus
from pay_way.enum.settlement import PaySettlement
from product.enum.review import ReviewStatus
from product.managers.image import ORDERED_IMAGES
from tenant.membership import is_store_staff
lazy from order.models.item import OrderItem
lazy from product.models.image import ProductImage


def purchase_items(*, user, product):
    """Order lines that entitle ``user`` to review ``product``.

    The single definition of a verified purchase: a line of the user's
    order that was delivered and paid for. That is COMPLETED, the state
    machine's closed, successful end, which a paid delivery reaches at
    once (``OrderLifecycleService.maybe_advance_to_completed``). It is also
    DELIVERED when the shopper pays at the door or to the carrier
    (``PaySettlement.collected_on_delivery``): the order then stays
    DELIVERED until the carrier's payout is reconciled, days later, which
    is the store's bookkeeping and says nothing about the shopper, who has
    paid and holds the goods, and whom the delivered email invites to
    review. PAID-but-undelivered, a delivered order still unpaid
    (transfer), CANCELED, RETURNED and REFUNDED orders prove nothing about
    the customer having kept the goods. The review gate
    (``ProductReviewViewSet.perform_create``) and the ``verified_purchase``
    flag both read it, so they cannot drift apart.
    """
    return OrderItem.objects.filter(
        Q(order__status=OrderStatus.COMPLETED)
        | Q(
            order__status=OrderStatus.DELIVERED,
            order__pay_way__settlement__in=PaySettlement.collected_on_delivery(),
        ),
        order__user=user,
        product=product,
    )


class ProductReviewQuerySet(TranslatableOptimizedQuerySet):
    """
    Optimized QuerySet for ProductReview model.

    Provides chainable methods for common operations and
    standardized `for_list()` and `for_detail()` methods.
    """

    def with_translations(self) -> Self:
        """Prefetch translations for better performance."""
        return self.prefetch_related("translations")

    def with_user(self) -> Self:
        """Select related user."""
        return self.select_related("user")

    def with_product(self) -> Self:
        """Select related product with translations, its images and its
        variant group.

        The images land in ``_prefetched_images``, which
        ``Product.main_image_path`` and ``Product.image_paths`` read
        instead of querying per row.
        """
        return self.select_related(
            "product", "product__variant_group"
        ).prefetch_related(
            "product__translations",
            "product__variant_group__translations",
            Prefetch(
                "product__images",
                queryset=ProductImage.objects.order_by(*ORDERED_IMAGES),
                to_attr="_prefetched_images",
            ),
        )

    def with_product_images(self) -> Self:
        """Prefetch product images."""
        return self.prefetch_related("product__images__translations")

    def with_answer(self) -> Self:
        """Join the store's answer (``ProductReview.store_answer``)."""
        return self.select_related("answer")

    def with_verified_purchase(self) -> Self:
        """Annotate ``verified_purchase`` (see ``purchase_items``)."""
        return self.annotate(
            verified_purchase=Exists(
                purchase_items(
                    user=OuterRef("user_id"), product=OuterRef("product_id")
                )
            )
        )

    def for_list(self) -> Self:
        """
        Optimized queryset for list views.

        Includes user, product, translations, the store's answer and the
        verified-purchase flag.
        """
        return (
            self.with_translations()
            .with_user()
            .with_product()
            .with_answer()
            .with_verified_purchase()
        )

    def for_detail(self) -> Self:
        """
        Optimized queryset for detail views.

        Includes everything from for_list() plus product images.
        """
        return self.for_list().with_product_images()

    def visible_to(self, user):
        """Reviews this caller is allowed to see.

        The single definition of that rule. It used to live inline in
        ``ProductReviewViewSet.get_queryset`` while the product detail
        page's own ``reviews`` action did ``product.reviews.all()`` — so
        the two endpoints serving the same reviews disagreed, and the
        one on the storefront's busiest page was the permissive one. It
        returned reviews an admin had moderated to ``FALSE`` (spam) and
        reviews never approved at all, to anonymous callers.

        Store staff see everything (they moderate). A signed-in customer
        additionally sees their own review whatever its status, so a
        pending submission does not look lost. Everyone else sees
        approved reviews only.
        """
        if is_store_staff(user):
            return self
        if user is not None and getattr(user, "is_authenticated", False):
            return self.filter(
                models.Q(status=ReviewStatus.TRUE) | models.Q(user=user)
            )
        return self.filter(status=ReviewStatus.TRUE)

    def moderate(self, status: str) -> int:
        """Set ``status`` on every row through ``save``.

        ``save`` keeps ``is_published`` / ``published_at`` in step (see
        ``ProductReview.sync_publication``) and sends the signals that
        purge the storefront's cached reviews; one UPDATE would do
        neither, so an approved review stayed hidden until the cache
        TTL. Returns the number of rows changed.
        """
        return update_each(self, status=status)

    def approved(self):
        return self.filter(status=ReviewStatus.TRUE)

    def pending(self):
        return self.filter(status=ReviewStatus.NEW)

    def rejected(self):
        return self.filter(status=ReviewStatus.FALSE)

    def published(self):
        return self.filter(is_published=True)

    def visible(self):
        return self.filter(is_published=True)

    def for_product(self, product):
        if hasattr(product, "pk"):
            return self.filter(product=product.pk)
        return self.filter(product=product)

    def for_user(self, user):
        if hasattr(user, "pk"):
            return self.filter(user=user.pk)
        return self.filter(user=user)

    def by_rate(self, rate):
        return self.filter(rate=rate)

    def high_rated(self, min_rate=4):
        return self.filter(rate__gte=min_rate)

    def low_rated(self, max_rate=2):
        return self.filter(rate__lte=max_rate)

    def recent(self, days=30):
        cutoff_date = timezone.now() - timedelta(days=days)
        return self.filter(created_at__gte=cutoff_date)

    def with_comments(self):
        return self.filter(translations__comment__isnull=False).distinct()

    def without_comments(self):
        return self.filter(
            Q(translations__comment__isnull=True)
            | Q(translations__comment__exact="")
        ).distinct()

    def annotate_user_review_count(self):
        return self.annotate(user_review_count=Count("user__product_reviews"))


class ProductReviewManager(TranslatableOptimizedManager):
    """
    Manager for ProductReview model with optimized queryset methods.

    Usage in ViewSet:
        def get_queryset(self):
            if self.action == "list":
                return ProductReview.objects.for_list()
            return ProductReview.objects.for_detail()
    """

    queryset_class = ProductReviewQuerySet

    def get_queryset(self) -> ProductReviewQuerySet:
        return ProductReviewQuerySet(self.model, using=self._db)

    def for_list(self) -> ProductReviewQuerySet:
        """Return optimized queryset for list views."""
        return self.get_queryset().for_list()

    def for_detail(self) -> ProductReviewQuerySet:
        """Return optimized queryset for detail views."""
        return self.get_queryset().for_detail()
