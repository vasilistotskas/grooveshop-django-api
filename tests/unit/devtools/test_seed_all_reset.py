"""``seed_all --reset-apps`` removes rows for good.

A soft-delete model's own queryset only marks its rows deleted, so a reset
through it left every product and builder document behind, flagged.
"""

from __future__ import annotations

import io

import pytest
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount, SocialApp
from django.apps import apps
from django.conf import settings
from django.core.management import CommandError, call_command
from django.core.management.color import no_style
from django.db import connection, transaction
from django.db.models import ProtectedError
from django_tenants.routers import TenantSyncRouter
from django_tenants.utils import get_public_schema_name, schema_context
from knox.models import AuthToken

from devtools.utils import seed_reset
from devtools.utils.seed_reset import ResetManager
from loyalty.factories.transaction import PointsTransactionFactory
from loyalty.models.transaction import PointsTransaction
from order.factories.item import OrderItemFactory
from order.factories.order import OrderFactory
from order.factories.payment_transaction import PaymentTransactionFactory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from product.factories.product import ProductFactory
from product.models.product import Product
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsShipment
from tag.factories.tag import TagFactory
from tag.models import Tag
from tests.utils.staff import store_tenant
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from vat.models import Vat

pytestmark = pytest.mark.django_db


def test_a_reset_removes_soft_delete_rows_for_good(demo_tenant):
    ProductFactory(num_images=0, num_reviews=0)
    ProductFactory(num_images=0, num_reviews=0).delete()

    ResetManager(io.StringIO(), no_style()).reset_apps_data(["product"])

    assert not Product._base_manager.exists()


@pytest.mark.parametrize(
    "reset",
    [
        lambda manager: manager.reset_apps_data(["tag", "order"]),
        lambda manager: manager.reset_all_data(),
    ],
    ids=["reset-apps", "reset"],
)
def test_a_reset_of_a_store_with_orders_of_its_own_deletes_nothing(
    reset, bind_tenant_and_schema
):
    bind_tenant_and_schema(store_tenant("real_store"))
    tag = TagFactory()
    order = OrderFactory(num_order_items=0)

    with pytest.raises(CommandError) as refused:
        reset(ResetManager(io.StringIO(), no_style()))

    assert str(refused.value) == (
        f"Store {connection.schema_name!r} is not a demo store (its is_demo "
        "setting is off) and has orders of its own, which are tax records; "
        "nothing was deleted. Reset a demo store instead, or, if this one "
        "takes no real orders, turn on is_demo (Demo Store) on its page in "
        "the platform admin and run the reset again."
    )
    assert list(Tag.objects.values_list("pk", flat=True)) == [tag.pk]
    assert list(Order.objects.values_list("pk", flat=True)) == [order.pk]


def _seed_all_tag(demo_tenant, out, *flags):
    """``seed_all`` over the ``tag`` app alone, creating no rows itself."""
    call_command(
        "seed_all",
        "--schema",
        demo_tenant.schema_name,
        "--apps",
        "tag",
        "--count",
        "0",
        *flags,
        stdout=out,
        no_color=True,
    )


def test_the_command_reports_a_reset_on_the_stream_it_was_called_with(
    demo_tenant,
):
    """``BaseCommand.execute`` replaces ``self.stdout`` with the caller's
    ``stdout=``, so a reset built before that wrote to the old stream."""
    TagFactory()
    out = io.StringIO()

    _seed_all_tag(demo_tenant, out, "--reset-apps", "tag")

    assert "  Deleted 1 Tag records from tag\n" in out.getvalue()
    assert not Tag.objects.exists()


@pytest.mark.parametrize("flag", [["--reset-apps", "tag"], ["--reset"]])
def test_a_dry_run_resets_nothing(demo_tenant, flag):
    TagFactory()
    out = io.StringIO()

    _seed_all_tag(demo_tenant, out, "--dry-run", *flag)

    assert Tag.objects.count() == 1
    assert "Dry run: would reset" in out.getvalue()
    assert "Deleted" not in out.getvalue()


def test_reset_selects_only_store_models_across_the_registry():
    manager = ResetManager(io.StringIO(), no_style())
    in_list = TenantSyncRouter().app_in_list
    expected = {
        model
        for model in apps.get_models()
        # The package its code is in is a folder of the source tree.
        if (settings.SRC_DIR / model.__module__.split(".")[0]).is_dir()
        and in_list(model._meta.app_label, settings.TENANT_APPS)
        and not in_list(model._meta.app_label, settings.SHARED_APPS)
        and not model.__name__.endswith("Translation")
    }
    assert {
        model
        for model in apps.get_models()
        if manager._should_reset_model(model, manager.store_apps)
    } == expected


@pytest.mark.parametrize(
    "app", ["tenant", "user", "auth", "account", "knox", "djstripe"]
)
@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
def test_an_app_that_is_kept_refuses_the_whole_list(demo_tenant, app, flags):
    tag = TagFactory()
    with pytest.raises(CommandError) as refused:
        _seed_all_tag(
            demo_tenant, io.StringIO(), "--reset-apps", f"tag,{app}", *flags
        )
    assert str(refused.value) == (
        f"Seeding failed: Cannot reset app '{app}': only this project's own "
        "apps that live in store schemas alone can be reset."
    )
    assert list(Tag.objects.values_list("pk", flat=True)) == [tag.pk]


@pytest.mark.parametrize("all_apps", [True, False])
def test_reset_refuses_public_before_reading_orders(all_apps):
    manager = ResetManager(io.StringIO(), no_style())
    with (
        schema_context(get_public_schema_name()),
        pytest.raises(CommandError) as refused,
    ):
        if all_apps:
            manager.reset_all_data()
        else:
            manager.reset_apps_data(["tag"])
    assert str(refused.value) == (
        "Cannot reset the public schema. Pass --schema with a store name."
    )


def _reset_all(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda: "yes")
    assert ResetManager(io.StringIO(), no_style()).reset_all_data() is True


def test_a_reset_keeps_how_the_kept_accounts_sign_in(demo_tenant, monkeypatch):
    user = UserAccountFactory(image=None)
    EmailAddress.objects.filter(user=user).delete()
    kept = [
        EmailAddress.objects.create(user=user, email=user.email, verified=True),
        SocialApp.objects.create(provider="google", name="G", client_id="c"),
        SocialAccount.objects.create(user=user, provider="google", uid="1"),
        AuthToken.objects.create(user=user)[0],
    ]
    TagFactory()

    _reset_all(monkeypatch)

    assert not Tag.objects.exists()
    assert [type(row).objects.get(pk=row.pk) for row in kept] == kept


@pytest.mark.parametrize("everything", [True, False], ids=["reset", "order"])
def test_a_live_voucher_goes_with_its_order(
    demo_tenant, monkeypatch, everything
):
    shipment = AcsShipmentFactory(with_voucher=True)
    PaymentTransactionFactory(order=shipment.order)
    with pytest.raises(ProtectedError), transaction.atomic():
        AcsShipment.objects.all().delete()

    if everything:
        _reset_all(monkeypatch)
    else:
        ResetManager(io.StringIO(), no_style()).reset_apps_data(["order"])

    assert not AcsShipment.objects.exists()
    assert not PaymentTransaction.objects.exists()
    assert not Order.objects.exists()


@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
@pytest.mark.parametrize(
    ("names", "missing", "together"),
    [
        ("tag,product", "order", "order,product,tag"),
        # The products hold the rates, and the orders the products.
        ("tag,vat", "order, product", "order,product,tag,vat"),
        ("tag,shipping_acs", "order", "order,shipping_acs,tag"),
    ],
)
def test_rows_that_hold_a_named_app_refuse_and_name_what_to_add(
    demo_tenant, flags, names, missing, together
):
    vat, _ = Vat.objects.get_or_create(value=24)
    order = OrderFactory(num_order_items=0, shipping_provider=None)
    OrderItemFactory(
        order=order,
        product=ProductFactory(num_images=0, num_reviews=0, vat=vat),
    )
    AcsShipmentFactory(order=order)
    tag = TagFactory()

    with pytest.raises(CommandError) as refused:
        _seed_all_tag(demo_tenant, io.StringIO(), "--reset-apps", names, *flags)

    assert str(refused.value) == (
        f"Seeding failed: Cannot reset {', '.join(sorted(names.split(',')))} "
        f"without {missing}, whose rows depend on theirs; nothing was "
        f"deleted. Run it with --reset-apps {together}."
    )
    assert Tag.objects.filter(pk=tag.pk).exists()


def test_a_named_reset_that_fails_deletes_nothing(demo_tenant, monkeypatch):
    tag = TagFactory()
    ProductFactory(num_images=0, num_reviews=0)
    reset_rows = seed_reset._reset_rows
    emptied = []

    def fail_on_products(model):
        if model is Product:
            raise RuntimeError("stopped")
        emptied.append(model)
        return reset_rows(model)

    monkeypatch.setattr(seed_reset, "_reset_rows", fail_on_products)
    with pytest.raises(RuntimeError, match="stopped"):
        ResetManager(io.StringIO(), no_style()).reset_apps_data(
            ["tag", "product"]
        )

    assert Tag in emptied
    assert Tag.objects.filter(pk=tag.pk).exists()


def test_spaces_around_the_app_names_do_not_matter(demo_tenant):
    TagFactory()
    ProductFactory(num_images=0, num_reviews=0)

    _seed_all_tag(demo_tenant, io.StringIO(), "--reset-apps", " tag , product ")

    assert not Tag.objects.exists()
    assert not Product._base_manager.exists()


@pytest.mark.parametrize(
    ("names", "message"),
    [
        *(
            (
                names,
                (
                    f"--reset-apps {names!r} has an empty app name. Give app "
                    "labels separated by commas, such as tag,vat."
                ),
            )
            for names in ("", " ", "tag,", "tag,,vat")
        ),
        ("tag,tags", "Cannot reset app 'tags': no such app."),
    ],
)
def test_an_empty_or_unknown_name_is_refused(demo_tenant, names, message):
    TagFactory()

    with pytest.raises(CommandError) as refused:
        _seed_all_tag(demo_tenant, io.StringIO(), "--reset-apps", names)

    assert str(refused.value) == f"Seeding failed: {message}"
    assert Tag.objects.count() == 1


def test_a_full_reset_takes_no_list_of_apps(demo_tenant):
    TagFactory()

    with pytest.raises(CommandError) as refused:
        _seed_all_tag(
            demo_tenant, io.StringIO(), "--reset", "--reset-apps", "tag"
        )

    assert str(refused.value) == (
        "Error: argument --reset-apps: not allowed with argument --reset"
    )
    assert Tag.objects.count() == 1


def test_a_kept_accounts_xp_goes_with_its_transactions(demo_tenant):
    user = UserAccountFactory(image=None)
    PointsTransactionFactory(user=user, points=40)
    UserAccount.objects.filter(pk=user.pk).update(total_xp=40)
    manager = ResetManager(io.StringIO(), no_style())

    manager.reset_apps_data(["tag"])
    user.refresh_from_db()
    assert user.total_xp == 40

    manager.reset_apps_data(["loyalty"])
    user.refresh_from_db()
    assert user.total_xp == 0
    assert not PointsTransaction.objects.exists()


def test_no_at_the_prompt_ends_the_command(demo_tenant, monkeypatch):
    tag = TagFactory()
    monkeypatch.setattr("builtins.input", lambda: "no")
    out = io.StringIO()

    call_command(
        "seed_all",
        *("--schema", demo_tenant.schema_name, "--reset"),
        *("--apps", "tag", "--count", "1"),
        stdout=out,
        no_color=True,
    )

    assert out.getvalue().endswith("Reset cancelled.\n")
    assert list(Tag.objects.values_list("pk", flat=True)) == [tag.pk]
