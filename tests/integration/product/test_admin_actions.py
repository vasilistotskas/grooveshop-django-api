"""The product admin's row and bulk actions.

Three defects, each verified by execution:

* "Duplicate as draft" set `clone.uuid = None` under a comment saying
  "regenerates". `UUIDModel.uuid` is `UUIDField(default=uuid4,
  unique=True)` with no `null=True`, and an explicit None OVERRIDES the
  default — so the INSERT sent NULL and the action always 500ed.

* "Apply custom discount" rebuilt its queryset from
  `request.session["selected_product_ids"]`, discarding the selection
  Django had already built from the POSTed `_selected_action` ids. The
  session is shared across TABS.

* Both discount actions used `queryset.update()`, which emits no
  `post_save` — so simple-history wrote no row, `product_price_lowered`
  was never sent, and not one price-drop alert reached the customers who
  subscribed to it. Measured: 0 receivers fired vs 1 for an instance
  save.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.admin import helpers
from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.db import IntegrityError, transaction
from django.db.models.signals import post_save
from django.test import RequestFactory
from django.urls import reverse
from django.utils.translation import override

from product.admin.product import ProductAdmin
from product.factories.product import ProductFactory
from product.models.product import Product
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def product_admin():
    return ProductAdmin(Product, AdminSite())


@pytest.fixture
def operator(db):
    """A real user: the admin actions check model permissions."""
    return UserAccountFactory(num_addresses=0, is_staff=True, is_superuser=True)


def _with_messages(request):
    """`duplicate_product_row` uses the module-level `messages` API,
    which needs a storage backend the RequestFactory does not attach."""
    request.session = getattr(request, "session", {})
    request._messages = FallbackStorage(request)
    return request


@pytest.fixture
def request_factory():
    return RequestFactory()


def _make_product(**kwargs):
    return ProductFactory(num_images=0, num_reviews=0, **kwargs)


def test_duplicating_a_product_does_not_500(
    product_admin, request_factory, operator
):
    original = _make_product(active=True, external_reference="woo:5")
    request = _with_messages(
        request_factory.post("/admin/", {"_form_submitted": "on"})
    )
    request.user = operator

    with patch.object(ProductAdmin, "message_user"):
        product_admin.duplicate_product_row(request, original.pk)

    clone = Product.objects.exclude(pk=original.pk).order_by("-pk").first()
    assert clone is not None, "no clone was created"
    assert clone.uuid is not None
    assert clone.uuid != original.uuid, "the clone reused the original's uuid"
    assert clone.active is False, "a duplicate must start as a draft"
    assert clone.external_reference is None, "the reference is unique"


def test_the_discount_form_uses_the_posted_selection_not_the_session(
    product_admin, request_factory, operator
):
    """The session is shared across tabs; the POST is not."""
    chosen = _make_product(active=True)
    bystander = _make_product(active=True)

    request = request_factory.post(
        "/admin/",
        {
            helpers.ACTION_CHECKBOX_NAME: [str(chosen.pk)],
            "apply": "1",
            "discount_percent": "70",
        },
    )
    request.user = operator
    request.session = {
        # What another tab left behind.
        "selected_product_ids": [chosen.pk, bystander.pk]
    }

    with patch.object(ProductAdmin, "message_user"):
        product_admin.apply_custom_discount(
            request, Product.objects.filter(pk=chosen.pk)
        )

    chosen.refresh_from_db()
    bystander.refresh_from_db()
    assert chosen.discount_percent == Decimal(70)
    assert bystander.discount_percent != Decimal(70), (
        "a product from another tab's selection was discounted"
    )


def test_applying_a_discount_fires_the_price_drop_path(
    product_admin, request_factory, operator
):
    product = _make_product(active=True, discount_percent=Decimal(0))
    fired = []

    def spy(sender, instance, **kwargs):
        fired.append(instance.pk)

    request = request_factory.post(
        "/admin/",
        {
            helpers.ACTION_CHECKBOX_NAME: [str(product.pk)],
            "apply": "1",
            "discount_percent": "40",
        },
    )
    request.user = operator
    request.session = {}

    post_save.connect(spy, sender=Product, dispatch_uid="zz_spy", weak=False)
    try:
        with patch.object(ProductAdmin, "message_user"):
            product_admin.apply_custom_discount(
                request, Product.objects.filter(pk=product.pk)
            )
    finally:
        post_save.disconnect(sender=Product, dispatch_uid="zz_spy")

    assert product.pk in fired, (
        "the discount was applied with a bulk UPDATE, so no history row, "
        "no price_lowered signal and no price-drop alert"
    )
    product.refresh_from_db()
    assert product.discount_percent == Decimal(40)


def test_clearing_a_discount_also_fires(
    product_admin, request_factory, operator
):
    product = _make_product(active=True, discount_percent=Decimal(30))
    fired = []

    def spy(sender, instance, **kwargs):
        fired.append(instance.pk)

    request = request_factory.post("/admin/")
    request.user = operator

    post_save.connect(spy, sender=Product, dispatch_uid="zz_spy2", weak=False)
    try:
        with patch.object(ProductAdmin, "message_user"):
            product_admin.clear_discount(
                request, Product.objects.filter(pk=product.pk)
            )
    finally:
        post_save.disconnect(sender=Product, dispatch_uid="zz_spy2")

    assert product.pk in fired
    product.refresh_from_db()
    assert product.discount_percent == Decimal(0)


def test_the_discount_page_renders_for_the_selection(client, operator):
    chosen = _make_product(active=True)
    _make_product(active=False)
    client.force_login(
        operator, backend="tenant.auth_backends.PlatformStaffBackend"
    )

    response = client.post(
        reverse("admin:product_product_changelist"),
        {
            "action": "apply_custom_discount",
            helpers.ACTION_CHECKBOX_NAME: [str(chosen.pk)],
        },
    )

    assert response.status_code == 200
    html = response.content.decode()
    assert 'name="discount_percent"' in html
    assert f'name="_selected_action" value="{chosen.pk}"' in html
    assert response.context["total_count"] == 1


@pytest.mark.parametrize(
    "identifier", [{"gtin": "4006381333931"}, {"mpn": "X"}]
)
def test_no_identifiers_form(
    product_admin, operator, request_factory, identifier
):
    request = request_factory.get("/")
    request.user = operator
    product = _make_product()
    form = product_admin.get_form(request, product)(
        {**identifier, "has_no_identifiers": True}, instance=product
    )
    with override("en"):
        assert form.errors["has_no_identifiers"] == [
            "Clear the GTIN and MPN before you tick this box."
        ]


@pytest.mark.parametrize(
    "identifier", [{"gtin": "4006381333931"}, {"mpn": "X"}]
)
def test_no_identifiers_constraint(identifier):
    product = _make_product(**identifier)
    with (
        pytest.raises(IntegrityError, match="product_no_identifiers_empty"),
        transaction.atomic(),
    ):
        Product.objects.filter(pk=product.pk).update(has_no_identifiers=True)


def test_no_identifiers_action(product_admin, operator, request_factory):
    request = _with_messages(request_factory.post("/"))
    request.user = operator
    products = [
        _make_product(**values)
        for values in (
            {},
            {"gtin": "4006381333931"},
            {"mpn": "X"},
            {"has_no_identifiers": True},
        )
    ]
    rows = Product.objects.filter(pk__in=[p.pk for p in products]).order_by(
        "pk"
    )
    with override("en"):
        product_admin.mark_no_identifiers(request, rows)
        assert [str(m) for m in request._messages] == [
            "Products marked without identifiers: 1. Skipped with a GTIN or MPN: 2."
        ]
    assert list(rows.values_list("has_no_identifiers", flat=True)) == [
        True,
        False,
        False,
        True,
    ]
    assert rows[0].updated_at > products[0].updated_at
    assert [p.updated_at for p in rows[1:]] == [
        p.updated_at for p in products[1:]
    ]
