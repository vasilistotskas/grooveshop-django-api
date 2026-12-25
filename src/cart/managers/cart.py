from __future__ import annotations

from datetime import timedelta
from typing import Self

from django.db import models, transaction
from django.utils import timezone

from cart.models.checkout_visit import CheckoutVisit
from cart.models.item import CartItem
from core.managers import OptimizedManager, OptimizedQuerySet
from core.store_settings import store_setting


def abandoned_hours() -> int:
    """How long a cart may sit idle before it counts as abandoned
    (``CART_ABANDONED_HOURS``, per store)."""
    return store_setting("CART_ABANDONED_HOURS")


def abandoned_cutoff():
    """The single line between an active cart and an abandoned one.

    `CART_ABANDONED_HOURS` is the operator-facing knob, and it also
    drives the cleanup task — so the API filters have to agree with it.
    They used to hardcode their own thresholds instead: 30 days on the
    cart filters, and on the item filters 24 hours for "active" against
    30 days for "abandoned", which left a cart idle for five days
    matching NEITHER.
    """
    return timezone.now() - timedelta(hours=abandoned_hours())


class CartQuerySet(OptimizedQuerySet):
    """
    Optimized QuerySet for Cart model.

    Provides chainable methods for common operations and
    standardized `for_list()` and `for_detail()` methods.
    """

    def delete(self) -> tuple[int, dict[str, int]]:
        """Delete these carts, their rows locked before their lines go
        (``Cart.lock_row``), lowest pk first as a merge locks them. The
        filters are judged again under the locks, so a sweep leaves a cart
        whose shopper came back while it waited."""
        with transaction.atomic():
            locked = list(
                self.model._base_manager.select_for_update()
                .filter(pk__in=self.values("pk"))
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            return super(CartQuerySet, self.filter(pk__in=locked)).delete()

    # As Django's own: never called from a template, nor on the manager.
    vars(delete).update(alters_data=True, queryset_only=True)

    def active(self) -> Self:
        return self.filter(last_activity__gte=abandoned_cutoff()).exclude(
            items__isnull=True
        )

    def abandoned(self) -> Self:
        return self.filter(last_activity__lt=abandoned_cutoff())

    def empty(self) -> Self:
        return self.filter(items__isnull=True)

    def with_items(self) -> Self:
        return self.filter(items__isnull=False)

    def for_user(self, user) -> Self:
        if user.is_authenticated:
            return self.filter(user=user)
        return self.none()

    def guest_carts(self) -> Self:
        return self.filter(user__isnull=True)

    def user_carts(self) -> Self:
        return self.filter(user__isnull=False)

    def with_user(self) -> Self:
        """Select related user."""
        return self.select_related("user")

    def with_items_prefetch(self) -> Self:
        """Prefetch cart items through the CartItem optimizer so each item's
        embedded product carries the counts / main image / attributes the
        serializer renders — otherwise serializing the cart N+1s per line
        (G0081)."""
        return self.prefetch_related(
            models.Prefetch("items", queryset=CartItem.objects.for_list())
        )

    def with_applied_codes(self) -> Self:
        """Prefetch the coupon rows the serializer lists per cart.

        `get_applied_coupon_codes` walks `obj.applied_codes` and follows
        `code__code`, so without this the staff cart LIST paid one query
        per row — and one more per row for the coupon itself.
        """
        return self.prefetch_related("applied_codes__code")

    def with_totals(self) -> Self:
        """Annotate with total quantity and items count."""
        return self.annotate(
            _total_quantity=models.Sum("items__quantity"),
            _items_count=models.Count("items", distinct=True),
        )

    def with_reminder_request(self) -> Self:
        """Annotate whether a guest asked to be reminded
        (``Cart.checkout_reminder_requested``), in the cart's own query: one
        look at the visit's primary key, and no address is read."""
        return self.annotate(
            _reminder_requested=models.Exists(
                CheckoutVisit.objects.consented().filter(
                    cart_id=models.OuterRef("pk")
                )
            )
        )

    def for_list(self) -> Self:
        """
        Optimized queryset for list views.

        Includes user, items with product data, applied codes, totals, and
        whether a checkout reminder is asked for.
        """
        return (
            self.with_user()
            .with_items_prefetch()
            .with_applied_codes()
            .with_totals()
            .with_reminder_request()
        )

    def for_detail(self) -> Self:
        """
        Optimized queryset for detail views.

        Includes everything from for_list() plus full item details.
        """
        return (
            self.with_user()
            .with_items_prefetch()
            .with_applied_codes()
            .with_totals()
            .with_reminder_request()
        )

    def expired(self, days=30) -> Self:
        cutoff_date = timezone.now() - timedelta(days=days)
        return self.filter(last_activity__lt=cutoff_date)

    def by_date_range(self, start_date, end_date) -> Self:
        return self.filter(created_at__date__range=[start_date, end_date])

    def recent(self, days=7) -> Self:
        cutoff_date = timezone.now() - timedelta(days=days)
        return self.filter(created_at__gte=cutoff_date)

    def by_country(self, country_code) -> Self:
        return self.filter(user__country__alpha_2=country_code)

    def with_specific_product(self, product) -> Self:
        return self.filter(items__product=product).distinct()


class CartManager(OptimizedManager):
    """
    Manager for Cart model with optimized queryset methods.

    Most methods are automatically delegated to CartQuerySet via __getattr__.
    Only methods with custom logic beyond simple delegation are explicitly defined.

    Usage in ViewSet:
        def get_queryset(self):
            return Cart.objects.for_detail()
    """

    queryset_class = CartQuerySet

    def get_queryset(self) -> CartQuerySet:
        return CartQuerySet(self.model, using=self._db)

    def for_list(self) -> CartQuerySet:
        """Return optimized queryset for list views."""
        return self.get_queryset().for_list()

    def for_detail(self) -> CartQuerySet:
        """Return optimized queryset for detail views."""
        return self.get_queryset().for_detail()

    # NOTE: a ``cleanup_expired()`` manager method used to live here. It
    # deleted ANY inactive cart — including a logged-in customer's saved
    # cart with items — after 30 days, and was wired to no scheduled task
    # (a foot-gun inviting a future engineer to schedule it). Removed:
    # cart cleanup is owned by the guest-only Celery tasks in
    # ``cart.tasks`` (``cleanup_abandoned_carts`` /
    # ``cleanup_old_guest_carts``), which never touch authenticated
    # users' carts.
