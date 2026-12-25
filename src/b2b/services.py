"""B2B wholesale program: gating, profile workflow, group pricing.

Pricing follows the ``PromotionEngine`` lesson — it is a CART-CONTEXT
computation, never a catalog mutation. Catalog caches (SWR HTML, cached
Nuxt product routes, Meilisearch ``final_price``, gateway feeds/MCP) all
stay retail; a resolved price map is bound onto the cart instance and
``CartItem`` money properties branch on it with a retail fallback.

Binding happens at the model/context level (not in serializers) because
``Cart.total_price`` feeds the checkout quote, shipping thresholds and
payment fees — a serializer-only override would desync what the
customer is shown from what the order is created at.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext
from djmoney.models.fields import MoneyField
from djmoney.money import Money

from b2b.enum import BusinessProfileStatus, ViesStatus
from b2b.models import BusinessProfile, CustomerGroup, PriceListItem
from b2b.tasks import (
    send_admin_new_business_profile_email,
    send_business_profile_status_email,
)
from b2b.vies import ViesClient, ViesUnavailableError
from core.store_settings import store_setting
from core.utils.numbers import NOT_A_NUMBER, NumberError, read_number
from product.models.product import Product, _quantize_cents
from tenant.celery import dispatch_on_commit
from tenant.features import feature_on

logger = logging.getLogger(__name__)

_PRICE = PriceListItem._meta.get_field("net_price")
assert isinstance(_PRICE, MoneyField)
#: The digits a price keeps before its decimals.
_PRICE_WHOLE_DIGITS = _PRICE.max_digits - _PRICE.decimal_places

ONE_HUNDRED = Decimal(100)


@dataclass(frozen=True)
class ResolvedPrice:
    """A group-resolved product price. ``net`` is VAT-exclusive,
    ``final`` is VAT-inclusive and capped at the retail final price."""

    net: Money
    final: Money


@dataclass
class B2BPricingContext:
    group: CustomerGroup
    prices: dict[int, ResolvedPrice]

    def price_for(self, product) -> ResolvedPrice:
        """The group price for ``product``, resolving lazily on a miss.

        The bulk map covers the items present at bind time; anything
        added AFTER the bind (an add-to-cart request prices the new
        line's ``price_at_add``; an item slipping into the order-create
        lock window) resolves here on first read and is memoized — so a
        bound cart can never silently price a line at retail.
        """
        resolved = self.prices.get(product.pk)
        if resolved is None:
            resolved = B2BPricingService.resolve_single(product, self.group)
            self.prices[product.pk] = resolved
        return resolved

    def resolve_all(self, products: Iterable[Product]) -> None:
        """Resolve the prices :meth:`price_for` is about to be asked for,
        in one lookup instead of one per product."""
        missing = [p for p in products if p.pk not in self.prices]
        if missing:
            self.prices.update(
                B2BPricingService.resolve_map(missing, self.group)
            )


class B2BService:
    @classmethod
    def is_enabled(cls) -> bool:
        """Plan AND merchant toggle — both must hold.

        The plan half is checked HERE rather than only on the b2b
        endpoints because cart resolution and order create run for
        everyone (guest checkout has no permission classes), so pricing
        would bypass an endpoint-only gate entirely. Read from the
        feature's row (``tenant.features``), so whatever else wholesale
        needs (customer accounts) is honoured here too.
        """
        return feature_on("wholesale")

    @classmethod
    def promotions_allowed(cls) -> bool:
        """Whether promotions/coupons stack on top of wholesale prices."""
        return bool(store_setting("B2B_ALLOW_PROMOTIONS"))

    @classmethod
    def loyalty_allowed(cls) -> bool:
        """Whether wholesale orders take part in the loyalty program.

        Governs BOTH halves — earning and redeeming. The points basis
        is the retail price, so a wholesale order would otherwise earn
        retail-basis points and let them be redeemed as a further
        discount on already-negotiated prices: a retail program
        subsidizing wholesale. Off by default; one switch so the two
        halves can never disagree.
        """
        return bool(store_setting("B2B_LOYALTY_ENABLED"))

    @classmethod
    def suppresses_loyalty(cls, cart) -> bool:
        """Whether this cart's loyalty redemption must be dropped.

        True only for a cart actually bound to wholesale pricing while
        the merchant keeps wholesale out of the loyalty program.
        """
        return (
            B2BPricingService.cart_pricing_active(cart)
            and not cls.loyalty_allowed()
        )

    @classmethod
    def resolve_group(cls, user) -> CustomerGroup | None:
        """The wholesale group pricing binds to, or None.

        None unless the feature is enabled, the user is authenticated,
        their profile is APPROVED, a group is assigned and active.
        """
        if user is None or not getattr(user, "is_authenticated", False):
            return None
        if not cls.is_enabled():
            return None
        profile = (
            BusinessProfile.objects.select_related("customer_group")
            .filter(user=user)
            .first()
        )
        if profile is None or not profile.is_approved:
            return None
        group = profile.customer_group
        if group is None or not group.is_active:
            return None
        return group

    # ── profile workflow ───────────────────────────────────────────

    # Fields whose change on an APPROVED profile forces a re-review.
    IDENTITY_FIELDS = ("company_name", "vat_id", "tax_office", "activity")

    # A VIES verdict stays fresh this long for identity-unchanged
    # resubmits (address edits, retries): every check is an outbound
    # HTTP call, so unconditional refreshing would make PUT /b2b/profile
    # a request amplifier against VIES.
    VIES_RECHECK_AFTER = timedelta(hours=24)

    @classmethod
    def submit_profile(cls, user, data: dict) -> BusinessProfile:
        """Create or update the caller's business profile.

        Re-review rules: a REJECTED profile re-enters PENDING on ANY
        resubmit (the rejection email promises re-review, and the fix
        may be address-only); an APPROVED one only when an identity
        field changed (address edits keep wholesale access); SUSPENDED
        stays SUSPENDED — leaving suspension is a merchant decision,
        not a self-service edit.

        The VIES snapshot refreshes when identity changed or the last
        verdict is stale/absent, degrading to UNAVAILABLE on outages —
        an admin decides either way. The check runs BEFORE the row lock
        below so a 5s upstream timeout never holds a transaction open.
        """
        # An unlocked read, used ONLY to decide whether to spend a VIES
        # call. Every decision that depends on it is re-derived from the
        # locked row below, because this read is separated from that
        # lock by an outbound HTTP request.
        existing = BusinessProfile.objects.filter(user=user).first()
        needs_vies = (
            existing is None
            or any(
                getattr(existing, field) != data.get(field, "")
                for field in cls.IDENTITY_FIELDS
            )
            or existing.vies_status
            in (ViesStatus.UNCHECKED, ViesStatus.UNAVAILABLE)
            or existing.vies_checked_at is None
            or timezone.now() - existing.vies_checked_at
            > cls.VIES_RECHECK_AFTER
        )
        vies_snapshot = (
            cls._vies_snapshot(data["vat_id"]) if needs_vies else None
        )

        with transaction.atomic():
            # get_or_create + row lock: two concurrent first-time PUTs
            # otherwise both pass a filter().first() check and the loser
            # 500s on the OneToOne constraint.
            profile, created = (
                BusinessProfile.objects.select_for_update().get_or_create(
                    user=user,
                    defaults={
                        field: data.get(field, "")
                        for field in cls.IDENTITY_FIELDS
                    },
                )
            )

            # Re-derived from the LOCKED row, not from the read above.
            # That read happened before a VIES call the docstring
            # deliberately keeps outside the transaction — up to a
            # five-second window in which the status can change under
            # us. Judging on the stale value, a merchant who suspended
            # this account during the window had the suspension lifted
            # by the customer's own edit, which is exactly what
            # "SUSPENDED stays SUSPENDED" is there to prevent; and an
            # approval landing in the window let an identity change slip
            # past re-review.
            previous_status = None if created else profile.status
            identity_changed = created or any(
                getattr(profile, field) != data.get(field, "")
                for field in cls.IDENTITY_FIELDS
            )

            for field in (
                *cls.IDENTITY_FIELDS,
                "billing_street",
                "billing_street_number",
                "billing_city",
                "billing_zipcode",
            ):
                if field in data:
                    setattr(profile, field, data[field])

            if previous_status == BusinessProfileStatus.REJECTED or (
                identity_changed
                and previous_status == BusinessProfileStatus.APPROVED
            ):
                profile.status = BusinessProfileStatus.PENDING

            if vies_snapshot is not None:
                cls._apply_vies(profile, vies_snapshot)
            profile.save()

        if (
            profile.status == BusinessProfileStatus.PENDING
            and previous_status != BusinessProfileStatus.PENDING
        ):
            cls._queue_admin_application_email(profile)
        return profile

    @classmethod
    def _vies_snapshot(cls, vat_id: str) -> dict:
        """Run the VIES check and return the snapshot field values."""
        snapshot: dict = {"vies_checked_at": timezone.now()}
        try:
            result = ViesClient().check_vat("EL", vat_id)
        except ViesUnavailableError as exc:
            snapshot.update(
                vies_status=ViesStatus.UNAVAILABLE,
                vies_error=str(exc)[:255],
                vies_name="",
                vies_address="",
            )
            logger.warning(
                "VIES unavailable while checking ΑΦΜ %s: %s", vat_id, exc
            )
            return snapshot
        snapshot.update(
            vies_status=(
                ViesStatus.VALID if result.valid else ViesStatus.INVALID
            ),
            vies_name=result.name[:255],
            vies_address=result.address[:255],
            vies_error="",
        )
        return snapshot

    @staticmethod
    def _apply_vies(profile: BusinessProfile, snapshot: dict) -> None:
        for field, value in snapshot.items():
            setattr(profile, field, value)

    @classmethod
    def recheck_vies(cls, profile: BusinessProfile) -> BusinessProfile:
        cls._apply_vies(profile, cls._vies_snapshot(profile.vat_id))
        profile.save(
            update_fields=[
                "vies_status",
                "vies_checked_at",
                "vies_name",
                "vies_address",
                "vies_error",
                "updated_at",
            ]
        )
        return profile

    # Review transitions re-fetch under a row lock and save ONLY the
    # workflow columns: the reviewer's in-memory row may be stale (the
    # customer can resubmit between page load and the click), and a
    # full-row save would silently clobber that resubmission.
    _REVIEW_FIELDS = (
        "status",
        "customer_group",
        "reviewed_by_id",
        "reviewed_at",
        "rejection_reason",
        "updated_at",
    )

    @classmethod
    def approve(
        cls, profile: BusinessProfile, *, group: CustomerGroup, reviewed_by
    ) -> BusinessProfile:
        with transaction.atomic():
            profile = BusinessProfile.objects.select_for_update().get(
                pk=profile.pk
            )
            profile.status = BusinessProfileStatus.APPROVED
            profile.customer_group = group
            profile.reviewed_by = reviewed_by
            profile.reviewed_at = timezone.now()
            profile.rejection_reason = ""
            profile.save(update_fields=cls._REVIEW_FIELDS)
            cls._queue_status_email(profile)
        return profile

    @classmethod
    def reject(
        cls, profile: BusinessProfile, *, reason: str, reviewed_by
    ) -> BusinessProfile:
        with transaction.atomic():
            profile = BusinessProfile.objects.select_for_update().get(
                pk=profile.pk
            )
            profile.status = BusinessProfileStatus.REJECTED
            profile.rejection_reason = reason
            profile.reviewed_by = reviewed_by
            profile.reviewed_at = timezone.now()
            profile.save(update_fields=cls._REVIEW_FIELDS)
            cls._queue_status_email(profile)
        return profile

    @classmethod
    def suspend(
        cls, profile: BusinessProfile, *, reviewed_by
    ) -> BusinessProfile:
        """Silently cut wholesale access — no email, deliberately."""
        with transaction.atomic():
            profile = BusinessProfile.objects.select_for_update().get(
                pk=profile.pk
            )
            profile.status = BusinessProfileStatus.SUSPENDED
            profile.reviewed_by = reviewed_by
            profile.reviewed_at = timezone.now()
            profile.save(update_fields=cls._REVIEW_FIELDS)
        return profile

    @classmethod
    def _queue_status_email(cls, profile: BusinessProfile) -> None:
        profile_id = profile.pk
        dispatch_on_commit(send_business_profile_status_email, [profile_id])

    @classmethod
    def import_price_lines(cls, group: CustomerGroup, text: str) -> dict:
        """Bulk-upsert price-list rows from pasted ``sku;net_price``
        lines.

        Hundreds of SKUs per tier are untenable one admin form at a
        time — this backs the Customer Group admin's "Import prices"
        dialog. Separator is ``;`` or ``,``; the decimal comma is
        accepted (Greek convention). Returns a summary dict:
        ``{"created": n, "updated": n, "errors": [str, …]}``.
        """

        created = 0
        updated = 0
        errors: list[str] = []
        for line_no, raw in enumerate(text.splitlines(), start=1):
            line = raw.strip()
            if not line:
                continue
            if ";" in line:
                parts = [part.strip() for part in line.split(";")]
            else:
                parts = [part.strip() for part in line.split(",", 1)]
            if len(parts) != 2 or not parts[0] or not parts[1]:
                errors.append(
                    gettext(
                        "Line %(line)d: expected 'sku;net_price', got %(text)r."
                    )
                    % {"line": line_no, "text": line}
                )
                continue
            sku, price_raw = parts
            try:
                net = read_number(price_raw)
                if net.adjusted() >= _PRICE_WHOLE_DIGITS:
                    raise NumberError(NOT_A_NUMBER)
            except NumberError:
                errors.append(
                    gettext("Line %(line)d: invalid price %(price)r.")
                    % {"line": line_no, "price": price_raw}
                )
                continue
            if net != _quantize_cents(net):
                errors.append(
                    gettext(
                        "Line %(line)d: a price has at most two decimals, "
                        "got %(price)r."
                    )
                    % {"line": line_no, "price": price_raw}
                )
                continue
            if net < 0:
                errors.append(
                    gettext("Line %(line)d: negative price %(price)r.")
                    % {"line": line_no, "price": price_raw}
                )
                continue
            product = Product.objects.filter(sku=sku).first()
            if product is None:
                errors.append(
                    gettext("Line %(line)d: unknown SKU %(sku)r.")
                    % {"line": line_no, "sku": sku}
                )
                continue
            _item, was_created = PriceListItem.objects.update_or_create(
                group=group,
                product=product,
                defaults={"net_price": Money(net, settings.DEFAULT_CURRENCY)},
            )
            if was_created:
                created += 1
            else:
                updated += 1
        return {"created": created, "updated": updated, "errors": errors}

    @classmethod
    def _queue_admin_application_email(cls, profile: BusinessProfile) -> None:
        profile_id = profile.pk
        dispatch_on_commit(send_admin_new_business_profile_email, [profile_id])


class B2BPricingService:
    """Resolves and binds group prices. All rounding is 2dp
    ROUND_HALF_UP via ``_quantize_cents`` — the AADE convention every
    other money path in the codebase uses."""

    @classmethod
    def resolve(
        cls,
        product,
        group: CustomerGroup,
        *,
        override_net: Decimal | None = None,
    ) -> ResolvedPrice:
        """Group price for one product.

        Rules: a fixed price-list override wins over the group percent;
        the retail ``discount_percent`` is NEVER stacked on top; the
        result is capped at ``product.final_price`` (the VAT-inclusive
        shelf price, retail discount already applied) so a wholesale
        buyer never pays MORE than a walk-in customer. The clamp is
        from above only — see ``_usable_override`` for why nothing
        guards the bottom.
        """
        currency = settings.DEFAULT_CURRENCY
        if override_net is not None:
            net_amount = _quantize_cents(Decimal(override_net))
        else:
            net_amount = _quantize_cents(
                product.price.amount
                * (ONE_HUNDRED - group.discount_percent)
                / ONE_HUNDRED
            )
        rate = product.vat_percent
        vat_factor = (ONE_HUNDRED + rate) / ONE_HUNDRED
        final_amount = _quantize_cents(net_amount * vat_factor)

        retail_final = product.final_price.amount
        if final_amount >= retail_final:
            final_amount = retail_final
            net_amount = _quantize_cents(final_amount / vat_factor)

        return ResolvedPrice(
            net=Money(net_amount, currency),
            final=Money(final_amount, currency),
        )

    @staticmethod
    def _usable_override(item) -> Decimal | None:
        """The override's amount, or None if the row cannot be honoured.

        Two ways a row cannot be honoured.

        **Wrong currency.** ``resolve`` works entirely in
        ``DEFAULT_CURRENCY`` — it reads ``product.price.amount`` and
        stamps that currency on the result — so taking ``.amount`` off a
        row in another currency would apply it at 1:1. Quietly charging
        a wholesale customer a dollar figure in euros is worse than
        falling back to the group's discount percent.

        **Negative amount.** ``resolve`` clamps a final price from above
        (at retail) and from nowhere else, so a negative net passes
        straight into the line total and adding the product makes the
        order cheaper.

        The field's ``currency_choices`` and ``MinMoneyValidator`` close
        the admin form, but both are form-layer only —
        ``objects.create`` and ``update_or_create`` bypass validators
        entirely — and rows written before them are still on disk. This
        is the enforcement point that every read passes through.
        """
        if item is None:
            return None

        currency = str(item.net_price.currency)
        if currency != settings.DEFAULT_CURRENCY:
            logger.error(
                "b2b: ignoring price override %s (group=%s product=%s) — "
                "currency %s is not %s and the resolver cannot convert; "
                "falling back to the group discount",
                item.pk,
                item.group_id,
                item.product_id,
                currency,
                settings.DEFAULT_CURRENCY,
            )
            return None

        amount = item.net_price.amount
        if amount < 0:
            logger.error(
                "b2b: ignoring price override %s (group=%s product=%s) — "
                "net price %s is negative, which would make the order "
                "cheaper for adding the product; falling back to the "
                "group discount",
                item.pk,
                item.group_id,
                item.product_id,
                amount,
            )
            return None

        return amount

    @classmethod
    def resolve_single(cls, product, group: CustomerGroup) -> ResolvedPrice:
        """Resolve ONE product (its own override lookup) — the lazy
        path behind ``B2BPricingContext.price_for``."""
        item = PriceListItem.objects.filter(
            group=group, product=product
        ).first()
        return cls.resolve(
            product,
            group,
            override_net=cls._usable_override(item),
        )

    @classmethod
    def resolve_map(
        cls, products, group: CustomerGroup
    ) -> dict[int, ResolvedPrice]:
        products = list(products)
        overrides = {}
        for item in PriceListItem.objects.filter(
            group=group, product_id__in=[p.pk for p in products]
        ):
            amount = cls._usable_override(item)
            if amount is not None:
                overrides[item.product_id] = amount
        return {
            product.pk: cls.resolve(
                product, group, override_net=overrides.get(product.pk)
            )
            for product in products
        }

    @classmethod
    def bind_cart(cls, cart, user) -> B2BPricingContext | None:
        """Attach the resolved price map to the cart instance.

        No-op (and unbinds nothing) for guests, non-approved users, or
        when the feature is off — every consumer falls back to retail
        through the ``getattr`` read in ``CartItem``.
        """
        if cart is None:
            return None
        group = B2BService.resolve_group(user)
        if group is None:
            return None
        products = [
            item.product for item in cart.items.select_related("product__vat")
        ]
        context = B2BPricingContext(
            group=group, prices=cls.resolve_map(products, group)
        )
        cart._b2b_pricing = context
        return context

    @classmethod
    def cart_pricing_active(cls, cart) -> bool:
        return getattr(cart, "_b2b_pricing", None) is not None

    @classmethod
    def min_order_value_unmet(cls, cart) -> Money | None:
        """The group's minimum order value when the BOUND cart is below
        it, else None.

        One authority for both consumers — the cart payload's
        ``below_minimum`` flag and order creation, which refuses the
        order before any payment is opened for it.
        """
        context = getattr(cart, "_b2b_pricing", None)
        if context is None:
            return None
        minimum = context.group.min_order_value
        if minimum.amount > 0 and cart.total_price.amount < minimum.amount:
            return minimum
        return None
