"""The demo store's shared shopper accounts, and how they are reset.

A prospect looking at a showcase can browse the catalogue as a guest,
but half of what the platform does only exists once you are signed in:
order history and tracking, saved addresses, favourites, the loyalty
ledger and tier, a gift-card balance, and — on the homepage — the
`loyalty_hero` band, which renders NOTHING for a signed-out visitor. So
the store publishes an account whose password is printed on its own
login page.

Two of them, kept apart on purpose. A B2B account changes every price
on the storefront, so a prospect handed the wholesale login would read
those numbers as the retail ones; the retail account is the one the
card advertises first.

Because the credentials are public, the account is shared and hostile
input is expected:

  - the credential mutations that could cost everyone the login are
    refused server-side (`src/core/demo_account.py`);
  - everything a visitor CAN change — orders, cart, reviews, comments,
    addresses, favourites, points, the gift card's balance — is wiped
    and rebuilt by `reset_demo_account`, which the nightly task runs.

What each account gets:

  - the shopper: fourteen orders across every status, with the ACS and
    BoxNow rows (and tracking events) an order in that state really has,
    a redeemed coupon, a part-spent gift card, a loyalty ledger that makes
    the account Silver, five notifications and a Cyprus address. No
    receipts: a demo store issues none (``MYDATA_ENABLED`` stays off), and
    a receipt is a real tax document, never a fixture;
  - the buyer: an approved business profile on the wholesale group's
    price list (a VAT number that cannot belong to anyone) and a few
    invoice-type orders. It signs in with the login the store already
    publishes — there is no third credential.

Orders are written with `bulk_create` and backdated, never through
`CheckoutService` or `save()` (see `src/devtools/demo_orders.py`). A seeded order
must not send a confirmation email, must not move stock, and must not
enter the state machine — it is a fixture, not a sale. The same goes for
everything that hangs off one: the carrier rows are written directly and
never reach a carrier, and the notifications skip the `post_save` that
would push them to a socket.

The package
-----------
``content`` holds the credentials and every dataset (addresses, orders,
points, notifications, the gift card, the wholesale buyer), ``seeding``
writes them, and ``reset`` wipes what a visitor made and rebuilds them,
which the nightly task runs.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal
from typing import Any

import phonenumbers
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.utils import timezone
from djmoney.money import Money

from b2b.enum import BusinessProfileStatus, ViesStatus
from b2b.models import BusinessProfile, CustomerGroup
from b2b.services import B2BPricingService
from country.models import Country
from devtools.demo_account.content import (
    ADDRESSES,
    B2B_EMAIL,
    B2B_PASSWORD,
    FAVOURITE_SLUGS,
    GIFT_CARD_AMOUNT,
    GIFT_CARD_CODE,
    GIFT_CARD_SPEND_NOTE,
    GIFT_CARD_SPENT,
    NOTIFICATIONS,
    ORDERS,
    POINTS,
    REDEEMED_BENEFIT,
    RETAIL_EMAIL,
    RETAIL_PASSWORD,
    STATUS_AGE_DAYS,
    WHOLESALE_ACTIVITY,
    WHOLESALE_ADDRESSES,
    WHOLESALE_BILLING,
    WHOLESALE_COMPANY,
    WHOLESALE_ORDERS,
    WHOLESALE_TAX_OFFICE,
    WHOLESALE_VAT_COUNTRY,
    WHOLESALE_VAT_ID,
    AddressRow,
    OrderRow,
)
from devtools.demo_orders import FixtureLine, FixtureOrder, create_orders
from devtools.demo_store.common import bump
from devtools.demo_store.content import CUSTOMER_GROUPS
from giftcard.enum import GiftCardTransactionKind
from giftcard.models import GiftCard, GiftCardTransaction
from giftcard.services import GiftCardService
from loyalty.models.transaction import PointsTransaction
from loyalty.services import LoyaltyService
from notification.models import Notification, NotificationUser
from order.enum.payment_transaction import PaymentTransactionKind
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.storefront_links import account_order_path
from pay_way.enum.settlement import PaySettlement
from pay_way.models import PayWay
from product.models import Product
from product.models.favourite import ProductFavourite
from promotion.models.code import PromotionCode
from promotion.models.redemption import PromotionRedemption
from region.models import Region
from shipping.enum import ShippingKind
from shipping.interfaces import get_provider
from shipping.models.provider import ShippingProvider
from user.models.address import UserAddress

logger = logging.getLogger(__name__)


def _ensure_user(email: str, password: str, first: str, last: str):
    """Get-or-create the account with a VERIFIED primary address.

    ``ACCOUNT_EMAIL_VERIFICATION`` is mandatory and
    ``ACCOUNT_LOGIN_METHODS`` is ``{"email"}``, so an account whose
    EmailAddress row is unverified cannot sign in at all — the card
    would publish credentials that do not work.

    ``set_password`` here is the MODEL method, which is deliberately not
    the adapter's: the adapter refuses a change on this very account.
    """
    user_model = get_user_model()
    user, created = user_model.objects.get_or_create(
        email=email,
        defaults={
            "first_name": first,
            "last_name": last,
            "is_active": True,
        },
    )
    user.first_name = first
    user.last_name = last
    user.is_active = True
    user.set_password(password)
    user.save()

    EmailAddress.objects.update_or_create(
        user=user,
        email=email,
        defaults={"verified": True, "primary": True},
    )
    return user, created


def _demo_phone(alpha_2: str) -> str:
    """libphonenumber's example mobile number for the country: valid for
    the checkout's phone check, and reserved for examples, so it rings
    nobody."""
    number = phonenumbers.example_number_for_type(
        alpha_2, phonenumbers.PhoneNumberType.MOBILE
    )
    return phonenumbers.format_number(
        number, phonenumbers.PhoneNumberFormat.E164
    )


def _seed_addresses(user, rows: Sequence[AddressRow] = ADDRESSES) -> int:
    """The account's saved addresses, complete enough to check out with.

    Region and phone used to be left empty. The checkout preselects the
    main saved address and requires both, and in saved-address mode it
    renders neither field, so «Continue to delivery» did nothing for
    either demo account (owner review, 2026-10-16).
    """
    countries = {
        country.alpha_2: country
        for country in Country.objects.filter(
            alpha_2__in={row.country for row in rows}
        )
    }
    regions = {
        region.alpha: region
        for region in Region.objects.filter(
            alpha__in={row.region for row in rows}
        )
    }
    written = 0
    for row in rows:
        _address, created = UserAddress.objects.update_or_create(
            user=user,
            title=row.title,
            defaults={
                "first_name": row.first_name,
                "last_name": row.last_name,
                "street": row.street,
                "street_number": row.street_number,
                "city": row.city,
                "zipcode": row.zipcode,
                "floor": row.floor,
                "is_main": row.is_main,
                "country": countries.get(row.country),
                "region": regions.get(row.region),
                "phone": _demo_phone(row.country),
            },
        )
        written += int(created)
    return written


def _seed_favourites(user) -> int:
    written = 0
    for slug in FAVOURITE_SLUGS:
        product = Product.objects.filter(slug=slug).first()
        if product is None:
            continue
        _row, created = ProductFavourite.objects.get_or_create(
            user=user, product=product
        )
        written += int(created)
    return written


def _address_for(row: OrderRow, addresses: Sequence[AddressRow]) -> AddressRow:
    """The account's own address in the order's country, main one first."""
    candidates = [a for a in addresses if a.country == row.country]
    return next((a for a in candidates if a.is_main), candidates[0])


def _coupon(row: OrderRow, subtotal: Decimal):
    """The code, and the discount it gives, for an order that redeems one.

    ``None`` when the store has no such code (a store that never ran the
    promotions step): the order is then written without a discount rather
    than with one nothing backs. A code the fixture cannot price raises —
    that is a mistake in the dataset, not in the store.
    """
    if not row.promotion_code:
        return None
    code = (
        PromotionCode.objects.select_related("promotion")
        .filter(code=row.promotion_code)
        .first()
    )
    if code is None:
        return None
    promotion = code.promotion
    if promotion.benefit_type != REDEEMED_BENEFIT:
        raise ValueError(
            f"{row.promotion_code}: only {REDEEMED_BENEFIT} coupons are priced"
        )
    minimum = promotion.min_subtotal
    if minimum is not None and subtotal < minimum.amount:
        raise ValueError(
            f"{row.promotion_code} needs {minimum}; the order is {subtotal}"
        )
    return code, Money(promotion.benefit_value, "EUR")


def _seed_orders(
    user,
    rows: Sequence[OrderRow],
    *,
    addresses: Sequence[AddressRow],
    profile=None,
) -> tuple[int, list[tuple[OrderRow, Any]]]:
    """Fixture orders, written silently and backdated.

    Returns how many were written and every ``(row, order)`` the account
    now has, so the follow-ups (carrier rows, redemptions) can
    run on orders that already existed too — a re-run converges.

    The writing itself is ``devtools.demo_orders.create_orders``; read
    its docstring for why none of this goes through ``save()``. With
    ``profile`` the account is a business: the lines are priced from its
    group's price list, as a wholesale cart does, and the order carries
    the buyer's company details and an invoice document type.
    """
    now = timezone.now()
    existing = {
        order.metadata["demo_seed"]: order
        for order in Order.objects.filter(
            user=user, metadata__has_key="demo_seed"
        )
    }
    countries = {
        country.alpha_2: country
        for country in Country.objects.filter(
            alpha_2__in={row.country for row in rows}
        )
    }
    providers = {p.code: p for p in ShippingProvider.objects.all()}
    products = {
        product.slug: product
        for product in Product.objects.filter(
            slug__in={slug for row in rows for slug, _qty in row.items}
        ).select_related("vat")
    }
    card_exists = GiftCard.objects.filter(code=GIFT_CARD_CODE).exists()

    if profile is not None:

        def unit_price(product):
            return B2BPricingService.resolve_single(
                product, profile.customer_group
            ).final
    else:

        def unit_price(product):
            return product.final_price

    fixtures: list[FixtureOrder] = []
    pending: list[OrderRow] = []
    for row in rows:
        if row.days_ago in existing:
            continue
        lines = [
            FixtureLine(
                products[slug],
                quantity,
                unit_price(products[slug]),
                row.refunded,
            )
            for slug, quantity in row.items
            if slug in products
        ]
        pay_way = (
            PayWay.objects.filter(settlement=row.settlement)
            .order_by("id")
            .first()
        )
        if not lines or pay_way is None:
            continue

        address = _address_for(row, addresses)
        carrier = row.shipment.carrier if row.shipment else None
        subtotal = sum(
            (line.price.amount * line.quantity for line in lines), Decimal(0)
        )
        coupon = _coupon(row, subtotal)
        paid = row.payment_status in ("COMPLETED", "REFUNDED")
        placed_at = now - timedelta(days=row.days_ago)
        metadata: dict[str, Any] = {"demo_seed": row.days_ago}
        fields: dict[str, Any] = {
            "user": user,
            "email": user.email,
            "first_name": address.first_name,
            "last_name": address.last_name,
            "street": address.street,
            "street_number": address.street_number,
            "city": address.city,
            "zipcode": address.zipcode,
            "floor": address.floor,
            "country": countries.get(row.country),
            "pay_way": pay_way,
            "status": row.status,
            "payment_status": row.payment_status,
            # The gateway that took the money (docs/order/overview.md §1),
            # so only an order whose money moved names one.
            "payment_method": pay_way.provider_code if paid else "",
            "payment_method_fee": pay_way.cost,
            "shipping_price": Money(Decimal(row.shipping_price), "EUR"),
            "shipping_provider": providers.get(carrier or "flat_rate"),
            "shipping_kind": (
                row.shipment.kind
                if row.shipment
                else ShippingKind.HOME_DELIVERY
            ),
            "tracking_number": row.shipment.voucher if row.shipment else "",
            "shipping_carrier": carrier or "",
            "customer_notes": row.customer_notes,
        }
        if coupon is not None:
            code, discount = coupon
            fields["discount_amount"] = discount
            metadata["promotions"] = [
                {
                    "promotion_id": code.promotion_id,
                    "name": code.promotion.safe_translation_getter(
                        "name", any_language=True
                    )
                    or "",
                    "code": code.code,
                    "amount": str(discount.amount),
                }
            ]
        if row.gift_card and card_exists:
            fields["gift_card_amount"] = Money(GIFT_CARD_SPENT, "EUR")
            metadata["gift_cards"] = [
                {"code": GIFT_CARD_CODE, "amount": str(GIFT_CARD_SPENT)}
            ]
        if profile is not None:
            street, number, city, zipcode = WHOLESALE_BILLING
            group = profile.customer_group
            fields.update(
                document_type="INVOICE",
                billing_vat_id=profile.vat_id,
                billing_country=WHOLESALE_VAT_COUNTRY,
                billing_company_name=profile.company_name,
                billing_tax_office=profile.tax_office,
                billing_activity=profile.activity,
                billing_street=street,
                billing_street_number=number,
                billing_city=city,
                billing_zipcode=zipcode,
            )
            metadata["b2b_pricing"] = {
                "group_id": group.pk,
                "group_name": group.name,
                "discount_percent": str(group.discount_percent),
            }
        fixtures.append(
            FixtureOrder(
                fields=fields,
                lines=lines,
                placed_at=placed_at,
                updated_at=min(
                    now,
                    placed_at + timedelta(days=STATUS_AGE_DAYS[row.status]),
                ),
                metadata=metadata,
            )
        )
        pending.append(row)

    for row, order in zip(pending, create_orders(fixtures), strict=True):
        existing[row.days_ago] = order
    return len(pending), [
        (row, existing[row.days_ago])
        for row in rows
        if row.days_ago in existing
    ]


def _seed_shipment(row: OrderRow, order, now) -> bool:
    """The parcel the order shipped under, written by its carrier
    (``create_demo_shipment``)."""
    shipment = row.shipment
    if shipment is None:
        return False
    carrier = get_provider(shipment.carrier)
    if carrier.shipment_for_order(order) is not None:
        return False

    weight = sum(
        int(item.product.weight.g) * item.quantity
        for item in order.items.select_related("product")
        if item.product.weight
    )
    collected = (
        PaySettlement(order.pay_way.settlement)
        in PaySettlement.collected_on_delivery()
    )
    carrier.create_demo_shipment(
        order,
        shipment,
        placed_at=order.created_at,
        now=now,
        collect=order.amount_due if collected else Money(0, "EUR"),
        weight_grams=weight,
    )
    return True


def _seed_refund(order) -> bool:
    """The charge and the full refund behind a REFUNDED demo order.

    The turnover report reads a return from the payment ledger, never from
    ``payment_status``, so an order written REFUNDED with no ledger would
    count as a sale that was never paid back. Written as rows, not through
    ``LedgerEntries.record_refund``: that saves the order, and a seeded
    order must stay out of its signals (``devtools.demo_orders``).
    """
    if order.payment_status != "REFUNDED" or order.amount_due.amount <= 0:
        return False
    provider = order.pay_way.provider_code
    reference = f"DEMO-{order.uuid}"
    charge, created = PaymentTransaction.objects.get_or_create(
        provider=provider,
        provider_reference=reference,
        kind=PaymentTransactionKind.CHARGE,
        defaults={"order": order, "amount": order.amount_due},
    )
    refund, refunded = PaymentTransaction.objects.get_or_create(
        provider=provider,
        provider_reference=reference,
        kind=PaymentTransactionKind.REFUND,
        defaults={
            "order": order,
            "amount": order.amount_due,
            "charge": charge,
        },
    )
    # ``created_at`` is ``auto_now_add``: the rows are backdated to the
    # order's own history.
    if created:
        PaymentTransaction.objects.filter(pk=charge.pk).update(
            created_at=order.created_at
        )
    if refunded:
        PaymentTransaction.objects.filter(pk=refund.pk).update(
            created_at=order.status_updated_at
        )
    return created or refunded


def _seed_redemption(order, user) -> bool:
    """The coupon the order redeemed, as the usage-limit ledger sees it."""
    written = False
    for entry in order.metadata.get("promotions", []):
        code = (
            PromotionCode.objects.select_related("promotion")
            .filter(code=entry["code"])
            .first()
        )
        if code is None:
            continue
        redemption, created = PromotionRedemption.objects.get_or_create(
            promotion=code.promotion,
            order=order,
            defaults={
                "code": code,
                "user": user,
                "email": order.email,
                "amount": Money(Decimal(entry["amount"]), "EUR"),
            },
        )
        if created:
            PromotionRedemption.objects.filter(pk=redemption.pk).update(
                created_at=order.created_at, updated_at=order.created_at
            )
            written = True
    return written


def _seed_gift_spend(order) -> bool:
    """The part of the demo gift card this order paid for.

    One ledger row for the card's whole life. The reset deletes the
    order, which sets the row's ``order`` to NULL; the next seed relinks
    that row to the rebuilt order. Writing a fresh spend each night
    instead would put a REDEEM and a compensating ADJUST per night onto a
    ledger that is append-only by design.
    """
    card = GiftCard.objects.filter(code=GIFT_CARD_CODE).first()
    if card is None or not order.gift_card_amount:
        return False
    spend = card.transactions.filter(
        kind=GiftCardTransactionKind.REDEEM, description=GIFT_CARD_SPEND_NOTE
    ).first()
    if spend is None:
        spend = GiftCardTransaction.objects.create(
            gift_card=card,
            kind=GiftCardTransactionKind.REDEEM,
            amount=-GIFT_CARD_SPENT,
            order=order,
            description=GIFT_CARD_SPEND_NOTE,
        )
        GiftCardTransaction.objects.filter(pk=spend.pk).update(
            created_at=order.created_at, updated_at=order.created_at
        )
        return True
    if spend.order_id == order.pk:
        return False
    GiftCardTransaction.objects.filter(pk=spend.pk).update(order=order)
    return True


def _seed_points(user, orders: dict[int, Any]) -> int:
    """The loyalty ledger, and the XP and tier it adds up to.

    The tier is whatever the account's XP earns under the store's own
    ladder (``LoyaltyService.get_user_tier``), never a name written here.
    It is written with ``update()``: saving the user would fire
    ``loyalty_tier_changed``, which pushes a live "you are now Silver"
    notification the prospect never earned in this session.
    """
    now = timezone.now()
    written = 0
    for row in POINTS:
        order = orders.get(row.order) if row.order is not None else None
        description = (
            f"{row.description} #{order.pk}" if order else row.description
        )
        transaction, created = PointsTransaction.objects.get_or_create(
            user=user,
            transaction_type=row.transaction_type,
            description=description,
            defaults={"points": row.points, "reference_order": order},
        )
        if created:
            moment = now - timedelta(days=row.days_ago)
            PointsTransaction.objects.filter(pk=transaction.pk).update(
                created_at=moment, updated_at=moment
            )
            written += 1

    # XP only ever goes up: the redemptions spend points, not experience.
    user.total_xp = sum(row.points for row in POINTS if row.points > 0)
    tier = LoyaltyService.get_user_tier(user)
    type(user).objects.filter(pk=user.pk).update(
        total_xp=user.total_xp, loyalty_tier=tier
    )
    user.loyalty_tier = tier
    return written


def _seed_notifications(user, orders: dict[int, Any]) -> int:
    """Five in-app notifications, some read, linking real places.

    The ``Notification`` is saved (nothing listens to it) but its
    ``NotificationUser`` is ``bulk_create``d: a ``post_save`` on that
    row queues the live WebSocket push, and a fixture must not announce
    itself to whoever is signed in.
    """
    now = timezone.now()
    written = 0
    for row in NOTIFICATIONS:
        order = orders.get(row.order) if row.order is not None else None
        link = account_order_path(order) if order else row.link
        if NotificationUser.objects.filter(
            user=user,
            notification__notification_type=row.notification_type,
            notification__link=link,
        ).exists():
            continue
        notification = Notification(
            kind=row.kind,
            category=row.category,
            notification_type=row.notification_type,
            link=link,
        )
        notification.set_current_language("el")
        notification.title = row.title_el
        notification.message = row.message_el
        notification.set_current_language("en")
        notification.title = row.title_en
        notification.message = row.message_en
        notification.save()
        moment = now - timedelta(days=row.days_ago)
        Notification.objects.filter(pk=notification.pk).update(
            created_at=moment, updated_at=moment
        )
        [link_row] = NotificationUser.objects.bulk_create(
            [
                NotificationUser(
                    user=user,
                    notification=notification,
                    seen=row.seen,
                    seen_at=moment if row.seen else None,
                )
            ]
        )
        NotificationUser.objects.filter(pk=link_row.pk).update(
            created_at=moment, updated_at=moment
        )
        written += 1
    return written


def _seed_gift_card(user) -> bool:
    """Issue the demo gift card through the service, on a fixed code.

    A PURCHASE needs a live payment, so the balance a prospect checks is
    an ADMIN-issued card rather than a bought one.

    The service generates a crypto-random code — correct for a real
    card, useless for a demo, because the card only demonstrates
    anything if the code is printed somewhere a visitor can copy. So it
    is renamed afterwards, which keeps the issue ledger the service
    writes rather than hand-rolling a card around it.
    """
    if GiftCard.objects.filter(code=GIFT_CARD_CODE).exists():
        return False
    try:
        card = GiftCardService.issue(
            Money(GIFT_CARD_AMOUNT, "EUR"),
            issued_to=user,
            recipient_email=user.email,
            description="Demo store showcase card",
        )
        GiftCard.objects.filter(pk=card.pk).update(code=GIFT_CARD_CODE)
    except Exception:
        logger.warning("Could not issue the demo gift card", exc_info=True)
        return False
    return True


def _seed_business_profile(user):
    """The wholesale account's approved business profile.

    Approved straight away, written directly: ``B2BService.approve``
    emails the applicant, and the profile is a fixture. In the group the
    wholesale step already priced, so the account sees group prices.
    """
    name, discount, minimum = CUSTOMER_GROUPS[0]
    group, _created = CustomerGroup.objects.get_or_create(
        name=name,
        defaults={
            "discount_percent": Decimal(discount),
            "min_order_value": Decimal(minimum),
            "is_active": True,
        },
    )
    street, number, city, zipcode = WHOLESALE_BILLING
    profile, created = BusinessProfile.objects.update_or_create(
        user=user,
        defaults={
            "status": BusinessProfileStatus.APPROVED,
            "customer_group": group,
            "company_name": WHOLESALE_COMPANY,
            "vat_id": WHOLESALE_VAT_ID,
            "tax_office": WHOLESALE_TAX_OFFICE,
            "activity": WHOLESALE_ACTIVITY,
            "billing_street": street,
            "billing_street_number": number,
            "billing_city": city,
            "billing_zipcode": zipcode,
            "vies_status": ViesStatus.UNCHECKED,
        },
    )
    if profile.reviewed_at is None:
        profile.reviewed_at = timezone.now()
        profile.save(update_fields=["reviewed_at"])
    return profile, created


def _seed_account_history(user, pairs, *, with_extras: bool) -> dict[str, int]:
    """Everything that hangs off the account's orders, idempotently.

    Invoices go last: they render a PDF, the one step that can fail for
    a reason of its own, and everything before it should still stand.
    """
    now = timezone.now()
    report: dict[str, int] = {}
    for row, order in pairs:
        bump(report, "shipments", int(_seed_shipment(row, order, now)))
        bump(report, "redemptions", int(_seed_redemption(order, user)))
        bump(report, "refunds", int(_seed_refund(order)))
        if row.gift_card:
            bump(report, "gift_card_spend", int(_seed_gift_spend(order)))
    if with_extras:
        orders = {row.days_ago: order for row, order in pairs}
        bump(report, "points", _seed_points(user, orders))
        bump(report, "notifications", _seed_notifications(user, orders))
    return report


def seed_demo_account() -> dict[str, int]:
    """Both shared accounts, with everything a signed-in demo needs."""
    report: dict[str, int] = {}

    retail, created = _ensure_user(
        RETAIL_EMAIL, RETAIL_PASSWORD, "Δήμος", "Δοκιμής"
    )
    bump(report, "retail_created" if created else "retail_unchanged")
    bump(report, "addresses", _seed_addresses(retail))
    bump(report, "favourites", _seed_favourites(retail))
    # Before the orders: one of them spends part of this card.
    if _seed_gift_card(retail):
        bump(report, "gift_card")
    written, pairs = _seed_orders(retail, ORDERS, addresses=ADDRESSES)
    bump(report, "orders", written)

    wholesale, created = _ensure_user(
        B2B_EMAIL, B2B_PASSWORD, "Χονδρική", "Επίδειξη"
    )
    bump(report, "b2b_created" if created else "b2b_unchanged")
    bump(
        report,
        "b2b_addresses",
        _seed_addresses(wholesale, WHOLESALE_ADDRESSES),
    )
    profile, created = _seed_business_profile(wholesale)
    bump(report, "b2b_profile" if created else "b2b_profile_unchanged")
    written, b2b_pairs = _seed_orders(
        wholesale,
        WHOLESALE_ORDERS,
        addresses=WHOLESALE_ADDRESSES,
        profile=profile,
    )
    bump(report, "b2b_orders", written)

    for key, value in _seed_account_history(
        retail, pairs, with_extras=True
    ).items():
        bump(report, key, value)
    for key, value in _seed_account_history(
        wholesale, b2b_pairs, with_extras=False
    ).items():
        bump(report, f"b2b_{key}", value)
    return report


def showcase_settings() -> dict[str, Any]:
    """The `DEMO_ACCOUNT_*` rows, for a tenant flagged ``is_demo``.

    Kept out of ``DEMO_SETTINGS`` on purpose: writing these publishes
    two passwords through ``/api/v1/settings/public``, which is correct
    for a showcase and wrong everywhere else.
    """
    return {
        "DEMO_ACCOUNT_ENABLED": True,
        "DEMO_ACCOUNT_EMAIL": RETAIL_EMAIL,
        "DEMO_ACCOUNT_PASSWORD": RETAIL_PASSWORD,
        "DEMO_ACCOUNT_B2B_EMAIL": B2B_EMAIL,
        "DEMO_ACCOUNT_B2B_PASSWORD": B2B_PASSWORD,
    }
