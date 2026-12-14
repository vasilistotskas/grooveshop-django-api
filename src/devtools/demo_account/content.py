"""The demo accounts' datasets: credentials, addresses, orders, loyalty
points, the gift card, notifications and the wholesale buyer.

Data only: the row types and the tuples ``devtools.demo_account.seeding``
writes and ``reset`` rebuilds every night. See ``seeding`` for what each
account gets and why.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

from core.enum import FloorChoicesEnum
from notification.enum import (
    NotificationCategoryEnum,
    NotificationKindEnum,
    NotificationTypeEnum,
)
from region.data.greece import GreekRegionCode
from shipping.demo import ShipmentRow
from shipping.enum import ShippingKind

RETAIL_EMAIL = "demo@grooveshop.space"


RETAIL_PASSWORD = "GrooveDemo-2026"


B2B_EMAIL = "demo-wholesale@grooveshop.space"


B2B_PASSWORD = "GrooveWholesale-2026"


@dataclass(frozen=True)
class AddressRow:
    title: str
    first_name: str
    last_name: str
    street: str
    street_number: str
    city: str
    zipcode: str
    floor: FloorChoicesEnum
    is_main: bool
    #: ``Region.alpha`` (ISO 3166-2). The checkout requires a region for
    #: a country that has them, so a saved address without one cannot
    #: be used as is.
    region: str
    #: ISO 3166-1 alpha-2.
    country: str = "GR"


@dataclass(frozen=True)
class OrderRow:
    """One fixture order.

    ``items`` is ``(product_slug, quantity)``; the price is taken from
    the product at seed time so the order never disagrees with the
    catalogue a prospect is looking at.
    """

    status: str
    payment_status: str
    #: How the shopper paid (``PaySettlement``). The fixture takes the
    #: store's first pay way with that settlement, so the order's
    #: ``pay_way`` and its payment fields always agree; with no such pay
    #: way the row is skipped, like a row whose products are missing.
    settlement: str
    #: Also the fixture's identity (``metadata["demo_seed"]``), so two
    #: rows of one account must not share it.
    days_ago: int
    items: tuple[tuple[str, int], ...]
    #: The carrier row the order has, if it shipped. It supplies the
    #: order's tracking number and carrier too.
    shipment: ShipmentRow | None = None
    #: The address it went to is the account's own in this country.
    country: str = "GR"
    #: EUR, as a string so the dataset never carries a float.
    shipping_price: str = "3.50"
    customer_notes: str = ""
    #: A coupon code from ``src/devtools/demo_promotions.py``; the order
    #: carries its discount and its redemption row.
    promotion_code: str = ""
    #: Spends ``GIFT_CARD_SPENT`` of the demo gift card.
    gift_card: bool = False
    #: Every line went back.
    refunded: bool = False


ADDRESSES: tuple[AddressRow, ...] = (
    AddressRow(
        title="Σπίτι",
        first_name="Δήμος",
        last_name="Δοκιμής",
        street="Τσιμισκή",
        street_number="100",
        city="Θεσσαλονίκη",
        zipcode="54622",
        floor=FloorChoicesEnum.THIRD_FLOOR,
        is_main=True,
        region=GreekRegionCode.CENTRAL_MACEDONIA,
    ),
    AddressRow(
        title="Γραφείο",
        first_name="Δήμος",
        last_name="Δοκιμής",
        street="Πανεπιστημίου",
        street_number="42",
        city="Αθήνα",
        zipcode="10679",
        floor=FloorChoicesEnum.FIRST_FLOOR,
        is_main=False,
        region=GreekRegionCode.ATTICA,
    ),
    AddressRow(
        title="Κύπρος",
        first_name="Δήμος",
        last_name="Δοκιμής",
        street="Λήδρας",
        street_number="52",
        city="Λευκωσία",
        zipcode="1011",
        floor=FloorChoicesEnum.SECOND_FLOOR,
        is_main=False,
        region="CY-01",
        country="CY",
    ),
)


#: The wholesale account is a business, not a traveller: it keeps the
#: two Greek addresses it always had.
WHOLESALE_ADDRESSES: tuple[AddressRow, ...] = ADDRESSES[:2]


#: Favourites are product slugs from ``src/devtools/demo_catalogue.py``. A
#: slug that no longer exists is skipped rather than failing the seed —
#: the catalogue is edited far more often than this list.
FAVOURITE_SLUGS: tuple[str, ...] = (
    "demo-powerbank-20k",
    "demo-cable-usbc-braided-black",
    "demo-earbuds-black",
    "demo-charger-gan-65w",
    "demo-case-clear",
    "demo-glass-privacy",
)


#: Where the parcels go. The lockers are named, never written to
#: ``BoxNowLocker`` (see ``src/shipping_boxnow/demo.py``).
_ACS_STATION = "ACS Θεσσαλονίκη — Κέντρο"


_ACS_STATION_ATHENS = "ACS Αθήνα — Κέντρο"


_LOCKER_THESSALONIKI = ShipmentRow(
    "boxnow",
    "",
    "",
    "BOX NOW Locker · Τσιμισκή 70",
    "demo-apm-3001",
    kind=ShippingKind.PICKUP_POINT,
)


_LOCKER_CYPRUS = ShipmentRow(
    "boxnow",
    "",
    "",
    "BOX NOW Locker · Λευκωσία, Λήδρας",
    "demo-apm-6001",
    destination_country="CY",
    kind=ShippingKind.PICKUP_POINT,
)


def _shipment(base: ShipmentRow, state: str, voucher: str) -> ShipmentRow:
    """A row for ``voucher`` in ``state``, going where ``base`` goes."""
    return replace(base, state=state, voucher=voucher)


#: Each row is a state a real order can hold. A paid order that was
#: delivered is COMPLETED — ``complete_paid_delivered_orders`` moves any
#: DELIVERED + paid order there within the hour, so a DELIVERED fixture
#: only ever re-entered the state machine. The collect-on-delivery
#: parcel to a BoxNow locker settles at the locker terminal.
#:
#: Fourteen orders, newest first: two on their way with a courier, one
#: in a BoxNow depot, a spread of delivered ones across ACS and BoxNow
#: (one to Cyprus), a return, a refund, a cancellation, and orders that
#: carry a coupon and a gift-card spend. The parcels still in
#: flight are the four newest, so their tracking is always fresh.
ORDERS: tuple[OrderRow, ...] = (
    OrderRow(
        status="PROCESSING",
        payment_status="COMPLETED",
        settlement="online",
        days_ago=1,
        items=(("demo-charger-gan-65w", 1), ("demo-case-clear", 1)),
    ),
    OrderRow(
        status="PROCESSING",
        payment_status="PENDING",
        settlement="courier_cash",
        days_ago=2,
        items=(
            ("demo-wireless-pad-white", 1),
            ("demo-cable-usbc-1m-white", 2),
        ),
        shipment=ShipmentRow(
            "acs", "new", "DEMO0000000002", _ACS_STATION, "", "GR"
        ),
    ),
    OrderRow(
        status="SHIPPED",
        payment_status="PENDING",
        settlement="courier_cash",
        days_ago=4,
        items=(
            ("demo-speaker-mint", 1),
            ("demo-cable-usbc-braided-black", 1),
        ),
        shipment=ShipmentRow(
            "acs", "out_for_delivery", "DEMO0000000004", _ACS_STATION
        ),
        shipping_price="4.20",
    ),
    OrderRow(
        status="SHIPPED",
        payment_status="PENDING",
        settlement="carrier_terminal",
        days_ago=5,
        items=(("demo-earbuds-black", 1),),
        shipment=_shipment(_LOCKER_THESSALONIKI, "in_depot", "DEMO0000000005"),
        shipping_price="2.50",
        customer_notes="Παράδοση μετά τις 17:00 παρακαλώ.",
    ),
    OrderRow(
        status="COMPLETED",
        payment_status="COMPLETED",
        settlement="online",
        days_ago=11,
        items=(("demo-powerbank-10k-white", 1), ("demo-charger-20w-white", 1)),
        shipment=_shipment(_LOCKER_THESSALONIKI, "delivered", "DEMO0000000011"),
        shipping_price="2.50",
        promotion_code="SAVE5",
    ),
    OrderRow(
        status="COMPLETED",
        payment_status="COMPLETED",
        settlement="courier_cash",
        days_ago=15,
        items=(("demo-mount-car-vent", 1), ("demo-charger-car-30w", 1)),
        shipment=ShipmentRow(
            "acs", "delivered", "DEMO0000000015", _ACS_STATION
        ),
        shipping_price="4.20",
    ),
    OrderRow(
        status="COMPLETED",
        payment_status="COMPLETED",
        settlement="online",
        days_ago=21,
        items=(
            ("demo-powerbank-20k", 1),
            ("demo-cable-usbc-braided-black", 2),
        ),
        shipment=ShipmentRow(
            "acs", "delivered", "DEMO0000000021", _ACS_STATION_ATHENS
        ),
    ),
    OrderRow(
        status="RETURNED",
        payment_status="COMPLETED",
        settlement="online",
        days_ago=26,
        items=(("demo-speaker-mini-grey", 1),),
        shipment=_shipment(_LOCKER_THESSALONIKI, "returned", "DEMO0000000026"),
        shipping_price="2.50",
    ),
    OrderRow(
        status="COMPLETED",
        payment_status="COMPLETED",
        settlement="carrier_terminal",
        days_ago=33,
        items=(
            ("demo-powerbank-magnetic", 1),
            ("demo-case-clear-magnetic", 1),
        ),
        shipment=_shipment(_LOCKER_CYPRUS, "delivered", "DEMO0000000033"),
        country="CY",
        shipping_price="5.90",
    ),
    OrderRow(
        status="CANCELED",
        payment_status="CANCELED",
        settlement="online",
        days_ago=40,
        items=(("demo-glass-privacy", 1),),
    ),
    OrderRow(
        status="REFUNDED",
        payment_status="REFUNDED",
        settlement="online",
        days_ago=47,
        items=(("demo-wireless-duo", 1),),
        shipment=ShipmentRow(
            "acs", "returned", "DEMO0000000047", _ACS_STATION_ATHENS
        ),
        refunded=True,
    ),
    OrderRow(
        status="COMPLETED",
        payment_status="COMPLETED",
        settlement="online",
        days_ago=55,
        items=(
            ("demo-stand-desk-black", 1),
            ("demo-organiser-cable", 1),
            ("demo-glass-2pack", 1),
        ),
        shipment=_shipment(_LOCKER_THESSALONIKI, "delivered", "DEMO0000000055"),
        shipping_price="2.50",
        gift_card=True,
    ),
    OrderRow(
        status="COMPLETED",
        payment_status="COMPLETED",
        settlement="courier_cash",
        days_ago=63,
        items=(("demo-charger-gan-45w", 1), ("demo-cable-usbc-2m-black", 1)),
        shipment=ShipmentRow(
            "acs", "delivered", "DEMO0000000063", _ACS_STATION
        ),
        shipping_price="4.20",
    ),
    OrderRow(
        status="COMPLETED",
        payment_status="COMPLETED",
        settlement="online",
        days_ago=72,
        items=(("demo-case-rugged", 1), ("demo-glass-camera", 1)),
    ),
)


#: How long after it was placed an order last changed state, by status.
STATUS_AGE_DAYS: dict[str, int] = {
    "PROCESSING": 0,
    "SHIPPED": 1,
    "CANCELED": 1,
    "COMPLETED": 6,
    "RETURNED": 9,
    "REFUNDED": 12,
}


@dataclass(frozen=True)
class PointsRow:
    transaction_type: str
    points: int
    description: str
    #: The ``days_ago`` of the order the points belong to, if any.
    order: int | None
    days_ago: int


#: A ledger a prospect can read: a welcome bonus, earnings from every
#: completed order, and two redemptions. The XP the earnings add up to
#: (``4250``) is what lifts the account to level 5 — Silver — and the
#: balance is what is left after the redemptions.
POINTS: tuple[PointsRow, ...] = (
    PointsRow("BONUS", 250, "Καλωσόρισμα", None, 80),
    PointsRow("EARN", 450, "Πόντοι από παραγγελία", 72, 72),
    PointsRow("EARN", 540, "Πόντοι από παραγγελία", 63, 63),
    PointsRow("EARN", 610, "Πόντοι από παραγγελία", 55, 55),
    PointsRow("REDEEM", -200, "Εξαργύρωση 200 πόντων σε έκπτωση", None, 48),
    PointsRow("EARN", 560, "Πόντοι από παραγγελία", 33, 33),
    PointsRow("EARN", 720, "Πόντοι από παραγγελία", 21, 21),
    PointsRow("EARN", 480, "Πόντοι από παραγγελία", 15, 15),
    PointsRow("EARN", 640, "Πόντοι από παραγγελία", 11, 11),
    PointsRow("REDEEM", -350, "Εξαργύρωση 350 πόντων σε έκπτωση", None, 8),
)


GIFT_CARD_CODE = "DEMO-GIFT-25"


GIFT_CARD_AMOUNT = Decimal("25.00")


#: What the card has already paid towards an order, so a prospect meets
#: a card with a history rather than a box-fresh one. Seeded once and
#: kept: the nightly reset relinks it to the rebuilt order instead of
#: writing a fresh spend every night onto an append-only ledger.
GIFT_CARD_SPENT = Decimal("8.50")


GIFT_CARD_BALANCE = GIFT_CARD_AMOUNT - GIFT_CARD_SPENT


GIFT_CARD_SPEND_NOTE = "Demo store showcase: part-spent card"


#: The coupon the account redeemed has to be a fixed-amount one — the
#: only kind the fixture knows how to price.
REDEEMED_BENEFIT = "FIXED_AMOUNT"


@dataclass(frozen=True)
class NotificationRow:
    notification_type: str
    kind: str
    category: str
    #: The ``days_ago`` of the order it is about; sets its link.
    order: int | None
    link: str
    title_el: str
    title_en: str
    message_el: str
    message_en: str
    days_ago: int
    seen: bool


#: Five, a mix of read and unread, covering the places a notification
#: links to: an order, the loyalty page and the offers.
NOTIFICATIONS: tuple[NotificationRow, ...] = (
    NotificationRow(
        NotificationTypeEnum.ACS_OUT_FOR_DELIVERY,
        NotificationKindEnum.INFO,
        NotificationCategoryEnum.SHIPPING,
        4,
        "",
        "Η παραγγελία σου είναι σε διανομή",
        "Your order is out for delivery",
        "Ο κούριερ της ACS έχει το δέμα σου και θα φτάσει σήμερα.",
        "The ACS courier has your parcel and will arrive today.",
        0,
        False,
    ),
    NotificationRow(
        NotificationTypeEnum.ORDER_SHIPPED,
        NotificationKindEnum.INFO,
        NotificationCategoryEnum.ORDER,
        5,
        "",
        "Η παραγγελία σου έφυγε από την αποθήκη",
        "Your order has left the warehouse",
        "Το δέμα σου είναι καθ' οδόν προς το BOX NOW locker που διάλεξες.",
        "Your parcel is on its way to the BOX NOW locker you chose.",
        1,
        False,
    ),
    NotificationRow(
        NotificationTypeEnum.LOYALTY_TIER_UP,
        NotificationKindEnum.SUCCESS,
        NotificationCategoryEnum.ACCOUNT,
        None,
        "/account/loyalty",
        "Έγινες Ασημένιο μέλος",
        "You are now a Silver member",
        "Κερδίζεις πια 25% περισσότερους πόντους σε κάθε παραγγελία.",
        "You now earn 25% more points on every order.",
        3,
        False,
    ),
    NotificationRow(
        NotificationTypeEnum.PRICE_DROP_FAVOURITE,
        NotificationKindEnum.INFO,
        NotificationCategoryEnum.PRODUCT,
        None,
        "/offers",
        "Έπεσε η τιμή ενός αγαπημένου σου",
        "A favourite of yours dropped in price",
        "Το Powerbank 20.000mAh έχει τώρα έκπτωση — δες όλες τις προσφορές.",
        "The 20,000mAh power bank is on offer now: see every offer.",
        6,
        True,
    ),
    NotificationRow(
        NotificationTypeEnum.ORDER_DELIVERED,
        NotificationKindEnum.SUCCESS,
        NotificationCategoryEnum.ORDER,
        11,
        "",
        "Η παραγγελία σου παραδόθηκε",
        "Your order was delivered",
        "Το δέμα σου παραλήφθηκε από το locker. Ευχαριστούμε!",
        "Your parcel was collected from the locker. Thank you!",
        9,
        True,
    ),
)


#: A business that cannot exist. ``999999993`` passes the ΑΦΜ checksum
#: (``b2b.validators.is_valid_greek_vat``) so a wholesale checkout
#: accepts it, and reads as a placeholder. ``EL`` + nine digits is the
#: VIES form; the profile stores the nine digits, as the platform
#: normalises them. It was never submitted to VIES, so its status stays
#: ``UNCHECKED`` rather than claiming a verification that did not happen.
WHOLESALE_COMPANY = "Δοκιμαστική Χονδρική ΙΚΕ"


WHOLESALE_VAT_ID = "999999993"


WHOLESALE_VAT_COUNTRY = "GR"


WHOLESALE_TAX_OFFICE = "ΔΟΥ Θεσσαλονίκης"


WHOLESALE_ACTIVITY = "Χονδρικό εμπόριο αξεσουάρ κινητής τηλεφωνίας"


WHOLESALE_BILLING = ("Λεωφόρος Νίκης", "12", "Θεσσαλονίκη", "54621")


#: A few orders on the group's price list, paid the ways the store
#: really offers (a card online, cash to the courier). A business's invoice is
#: issued by hand in timologio, so the platform seeds no document for them.
WHOLESALE_ORDERS: tuple[OrderRow, ...] = (
    OrderRow(
        status="PROCESSING",
        payment_status="COMPLETED",
        settlement="online",
        days_ago=2,
        items=(
            ("demo-powerbank-10k-black", 12),
            ("demo-charger-gan-65w", 6),
            ("demo-earbuds-white", 6),
        ),
        shipping_price="0.00",
    ),
    OrderRow(
        status="COMPLETED",
        payment_status="COMPLETED",
        settlement="online",
        days_ago=9,
        items=(
            ("demo-cable-usbc-1m-black", 24),
            ("demo-charger-gan-45w", 10),
            ("demo-glass-2pack", 12),
            ("demo-case-clear", 12),
        ),
        shipment=ShipmentRow(
            "acs", "delivered", "DEMO0000001009", _ACS_STATION
        ),
        shipping_price="0.00",
    ),
    OrderRow(
        status="COMPLETED",
        payment_status="COMPLETED",
        settlement="courier_cash",
        days_ago=24,
        items=(
            ("demo-cable-usbc-braided-black", 20),
            ("demo-speaker-mini-grey", 8),
            ("demo-charger-gan-45w", 6),
        ),
        shipment=ShipmentRow(
            "acs", "delivered", "DEMO0000001024", _ACS_STATION_ATHENS
        ),
        shipping_price="0.00",
    ),
)
