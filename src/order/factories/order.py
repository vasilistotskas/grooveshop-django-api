import importlib
import random
from datetime import timedelta

import factory
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Count
from django.utils import timezone
from djmoney.money import Money
from faker import Faker
from phonenumber_field.phonenumber import PhoneNumber

from core.enum import FloorChoicesEnum, LocationChoicesEnum
from devtools.factories import ModelFactory
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import (
    PAYMENT_STATUSES_KEEPING_NOTHING,
    OrderStatus,
    PaymentStatus,
)
from order.factories.item import OrderItemFactory
from order.models.order import Order

User = get_user_model()

fake = Faker()


def get_or_create_user():
    if User.objects.exists():
        user = (
            User.objects.annotate(num_orders=Count("orders"))
            .order_by("num_orders")
            .first()
        )
    else:
        user_factory_module = importlib.import_module("user.factories.account")
        user_factory_class = user_factory_module.UserAccountFactory
        user = user_factory_class.create()
    return user


def get_or_create_country():
    """Prefer the seeded GR row; a random pick used to be harmless
    when GR was the only real candidate, but the CY seed migration
    (``src/country/migrations/0012_seed_iso_countries.py``) made it a genuine,
    always-present alternative with a STRICT 4-digit postal format —
    which this factory's generic ``zipcode`` (a locale-agnostic Faker
    postcode) does not reliably satisfy. A test that cares which
    country it gets already passes one explicitly.
    """
    Country = apps.get_model("country", "Country")
    gr = Country.objects.filter(alpha_2="GR").first()
    if gr is not None:
        return gr
    if Country.objects.exists():
        return Country.objects.order_by("?").first()
    country_factory_module = importlib.import_module("country.factories")
    country_factory_class = country_factory_module.CountryFactory
    return country_factory_class.create()


def get_or_create_region():
    """Prefer a GR region, matching ``get_or_create_country``'s
    deterministic GR default above — ``region`` is picked
    independently of ``country`` here, and since the CY region seed
    migration (``src/region/migrations/0010_seed_cyprus_regions.py``)
    added real CY-* rows, a purely random pick could hand a GR order a
    Cypriot region, which ``Order.clean()``'s region-belongs-to-
    country check now rejects.
    """
    Region = apps.get_model("region", "Region")
    gr_region = Region.objects.filter(country_id="GR").order_by("?").first()
    if gr_region is not None:
        return gr_region
    if Region.objects.exists():
        return Region.objects.order_by("?").first()
    region_factory_module = importlib.import_module("region.factories")
    region_factory_class = region_factory_module.RegionFactory
    return region_factory_class.create()


def get_or_create_pay_way():
    if apps.get_model("pay_way", "PayWay").objects.exists():
        return apps.get_model("pay_way", "PayWay").objects.order_by("?").first()
    else:
        pay_way_factory_module = importlib.import_module("pay_way.factories")
        pay_way_factory_class = pay_way_factory_module.PayWayFactory
        return pay_way_factory_class.create()


def generate_tracking_number():
    carriers = ["FEDEX", "UPS", "USPS", "DHL"]
    carrier = random.choice(carriers)

    if carrier == "FEDEX":
        return f"FEDEX-{fake.numerify('###########')}"
    elif carrier == "UPS":
        return f"1Z{fake.bothify('???#########')}"
    elif carrier == "USPS":
        return f"9{fake.numerify('############')}US"
    elif carrier == "DHL":
        return f"DHL-{fake.numerify('##########')}"
    return None


def generate_payment_data(status=None):
    payment_methods = ["CREDIT_CARD", "PAYPAL", "BANK_TRANSFER", "STRIPE"]
    payment_method = random.choice(payment_methods)
    payment_id: str = ""

    if payment_method == "CREDIT_CARD":
        payment_id = f"CC-{fake.numerify('###-###-###')}"
    elif payment_method == "PAYPAL":
        payment_id = f"PP-{fake.numerify('##########')}"
    elif payment_method == "BANK_TRANSFER":
        # ``Order.payment_id`` is unique, so the id space has to be wide
        # enough for a batch of orders (six digits was a million).
        payment_id = f"BT-{fake.numerify('############')}"
    elif payment_method == "STRIPE":
        payment_id = f"pi_{fake.lexify('?' * 24)}"

    if not status:
        if random.randint(1, 10) > 2:
            status = PaymentStatus.COMPLETED
        else:
            status = random.choice(
                [
                    PaymentStatus.PENDING,
                    PaymentStatus.PROCESSING,
                    PaymentStatus.FAILED,
                ]
            )

    return {
        "payment_id": payment_id,
        "payment_method": payment_method,
        "payment_status": status,
    }


class OrderFactory(ModelFactory[Order]):
    user = factory.LazyFunction(get_or_create_user)
    country = factory.LazyFunction(get_or_create_country)
    region = factory.LazyFunction(get_or_create_region)
    pay_way = factory.LazyFunction(get_or_create_pay_way)
    floor = factory.LazyFunction(
        lambda: random.choice([s[0] for s in FloorChoicesEnum.choices])
    )
    location_type = factory.LazyFunction(
        lambda: random.choice([s[0] for s in LocationChoicesEnum.choices])
    )
    email = factory.Faker("email")
    first_name = factory.Faker("first_name")
    last_name = factory.Faker("last_name")
    street = factory.Faker("street_name")
    # 1-3 digits: Faker's ``building_number`` can be five digits, which
    # the address rules reject as a postcode typed into the wrong field.
    street_number = factory.Faker("numerify", text="%##")
    city = factory.Faker("city")
    zipcode = factory.Faker("postcode")
    phone = factory.LazyAttribute(
        lambda _: PhoneNumber.from_string(fake.phone_number(), region="US")
    )
    customer_notes = factory.LazyFunction(
        lambda: (
            fake.paragraph(nb_sentences=2) if random.randint(1, 10) > 7 else ""
        )
    )
    status = factory.LazyFunction(
        lambda: random.choice([s[0] for s in OrderStatus.choices])
    )
    shipping_price = factory.LazyFunction(
        lambda: Money(
            fake.pydecimal(
                left_digits=2,
                right_digits=2,
                min_value=5,
                max_value=20,
                positive=True,
            ),
            settings.DEFAULT_CURRENCY,
        )
    )
    document_type = factory.LazyFunction(
        lambda: random.choice([s[0] for s in OrderDocumentTypeEnum.choices])
    )
    # A COMPLETED payment always has an amount due: ``Order.clean()``
    # refuses one with nothing due unless deductions cover the whole total,
    # so a zero here made about 1 in 25 default orders invalid and failed
    # any test that validated them. Every other status keeps the old mix.
    amount_due = factory.LazyAttribute(
        lambda o: (
            Money(
                fake.pydecimal(
                    left_digits=3,
                    right_digits=2,
                    min_value=10,
                    max_value=99,
                    positive=True,
                ),
                settings.DEFAULT_CURRENCY,
            )
            if o.payment_status == PaymentStatus.COMPLETED
            or random.randint(1, 10) > 3
            else Money(0, settings.DEFAULT_CURRENCY)
        )
    )
    # Never a payment that went back or was canceled: such an order is not to
    # be sent (``Order.ships_nothing``), which a test asks for by name.
    payment_status = factory.LazyFunction(
        lambda: random.choice(
            [
                status.value
                for status in PaymentStatus
                if status not in PAYMENT_STATUSES_KEEPING_NOTHING
            ]
        )
    )
    payment_id = factory.LazyFunction(
        lambda: f"payment_{fake.uuid4()}" if random.randint(1, 10) > 3 else ""
    )
    payment_method = factory.LazyFunction(
        lambda: (
            random.choice(["CREDIT_CARD", "PAYPAL", "BANK_TRANSFER", "STRIPE"])
            if random.randint(1, 10) > 3
            else ""
        )
    )
    # As checkout places it: a number says that its parcel goes with it, and no
    # courier is asked for a voucher then (``shipping.voucher_requests``).
    tracking_number = ""
    shipping_carrier = ""
    status_updated_at = factory.LazyFunction(
        lambda: (
            timezone.now() - timedelta(days=random.randint(0, 30))
            if random.randint(1, 10) > 3
            else None
        )
    )

    class Meta:
        model = Order
        skip_postgeneration_save = True

    @factory.post_generation
    def num_order_items(self, create, extracted, **kwargs):
        if not create:
            return

        if extracted is not None:
            if extracted > 0:
                # One distinct product per line: ``OrderItemFactory`` is
                # get-or-create on (order, product), so lines sharing a
                # product collapse into one.
                OrderItemFactory.create_batch_for_order(
                    order=self, count=extracted
                )
        else:
            count = random.randint(1, 5)
            OrderItemFactory.create_batch_for_order(order=self, count=count)

    @classmethod
    def create_with_consistent_status_data(cls, status=None, **kwargs):
        if status is None:
            status = random.choice([s[0] for s in OrderStatus.choices])

        now = timezone.now()
        data = {"status": status, "status_updated_at": now, **kwargs}

        if status in [
            OrderStatus.COMPLETED,
            OrderStatus.SHIPPED,
            OrderStatus.DELIVERED,
        ]:
            payment_data = generate_payment_data(PaymentStatus.COMPLETED)
            data.update(payment_data)
            data["amount_due"] = Money(
                fake.pydecimal(
                    left_digits=3,
                    right_digits=2,
                    min_value=10,
                    max_value=99,
                    positive=True,
                ),
                settings.DEFAULT_CURRENCY,
            )
        elif status == OrderStatus.CANCELED:
            payment_status = random.choice(
                [
                    PaymentStatus.FAILED,
                    PaymentStatus.CANCELED,
                    "",
                ]
            )
            if payment_status:
                payment_data = generate_payment_data(payment_status)
                data.update(payment_data)
        elif status == OrderStatus.REFUNDED:
            payment_data = generate_payment_data(PaymentStatus.REFUNDED)
            data.update(payment_data)
            data["amount_due"] = Money(
                fake.pydecimal(
                    left_digits=3,
                    right_digits=2,
                    min_value=10,
                    max_value=99,
                    positive=True,
                ),
                settings.DEFAULT_CURRENCY,
            )

        if status in [OrderStatus.SHIPPED, OrderStatus.DELIVERED]:
            tracking_number = generate_tracking_number()
            carrier = (
                tracking_number.split("-")[0]
                if "-" in tracking_number
                else random.choice(["FEDEX", "UPS", "USPS", "DHL"])
            )
            data["tracking_number"] = tracking_number
            data["shipping_carrier"] = carrier

        order = cls.create(**data)
        return order

    @classmethod
    def create_pending_order(cls, **kwargs):
        return cls.create_with_consistent_status_data(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            **kwargs,
        )

    @classmethod
    def create_processing_order(cls, **kwargs):
        return cls.create_with_consistent_status_data(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
            **kwargs,
        )

    @classmethod
    def create_shipped_order(cls, **kwargs):
        return cls.create_with_consistent_status_data(
            status=OrderStatus.SHIPPED, **kwargs
        )

    @classmethod
    def create_completed_order(cls, **kwargs):
        return cls.create_with_consistent_status_data(
            status=OrderStatus.COMPLETED, **kwargs
        )

    @classmethod
    def create_canceled_order(cls, **kwargs):
        return cls.create_with_consistent_status_data(
            status=OrderStatus.CANCELED, **kwargs
        )

    @classmethod
    def create_refunded_order(cls, **kwargs):
        order = cls.create_with_consistent_status_data(
            status=OrderStatus.REFUNDED,
            payment_status=PaymentStatus.REFUNDED,
            **kwargs,
        )

        if hasattr(order, "items") and order.items.exists():
            items = list(order.items.all())
            refund_all = random.choice([True, False])
            items_to_refund = (
                items
                if refund_all
                else random.sample(items, random.randint(1, len(items)))
            )

            for item in items_to_refund:
                full_refund = random.choice([True, False])
                if full_refund or item.quantity == 1:
                    refund_qty = item.quantity
                else:
                    refund_qty = random.randint(1, max(1, item.quantity - 1))

                item.refunded_quantity = refund_qty
                item.is_refunded = refund_qty == item.quantity
                item.save()

        return order
