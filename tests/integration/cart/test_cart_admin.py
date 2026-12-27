import re
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting

from cart.admin import (
    ActivityStatusFilter,
    CartAdmin,
    CartItemAdmin,
    CartItemInline,
    CartTypeFilter,
    TotalItemsFilter,
)
from cart.factories import CartFactory, CartItemFactory
from cart.models import Cart, CartItem
from core.utils.numbers import THOUSANDS_OR_WHOLE
from product.factories import ProductFactory
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import submit_change_page
from tests.utils.concurrency import in_thread
from user.factories import UserAccountFactory

pytestmark = pytest.mark.assert_english

User = get_user_model()


@pytest.fixture
def admin_request():
    factory = RequestFactory()
    request = factory.get("/admin/cart/cart/")
    request.user = Mock()
    request.user.is_authenticated = True
    request.user.is_staff = True
    request.user.is_superuser = True
    return request


def _annotated(cart_admin, cart):
    """The row as the changelist hands it to the column."""
    request = RequestFactory().get("/admin/cart/cart/")
    request.user = Mock(is_superuser=True, is_staff=True)
    return cart_admin.get_queryset(request).get(pk=cart.pk)


@pytest.fixture
def cart_admin():
    return CartAdmin(Cart, AdminSite())


@pytest.fixture
def cart_item_admin():
    return CartItemAdmin(CartItem, AdminSite())


@pytest.fixture
def cart_item_inline():
    return CartItemInline(CartItem, AdminSite())


@pytest.mark.django_db
class TestCartTypeFilter:
    def test_filter_lookups(self, admin_request):
        filter_instance = CartTypeFilter(
            admin_request, {}, Cart, CartAdmin(Cart, AdminSite())
        )
        lookups = filter_instance.lookups(admin_request, None)

        assert len(lookups) == 3
        lookup_values = [lookup[0] for lookup in lookups]
        assert "authenticated" in lookup_values
        assert "guest" in lookup_values
        assert "abandoned" in lookup_values

    def test_filter_parameter_name(self, admin_request):
        filter_instance = CartTypeFilter(
            admin_request, {}, Cart, CartAdmin(Cart, AdminSite())
        )
        assert filter_instance.parameter_name == "cart_type"


@pytest.mark.django_db
class TestActivityStatusFilter:
    def test_filter_lookups(self, admin_request):
        filter_instance = ActivityStatusFilter(
            admin_request, {}, Cart, CartAdmin(Cart, AdminSite())
        )
        lookups = filter_instance.lookups(admin_request, None)

        assert len(lookups) == 3
        lookup_values = [lookup[0] for lookup in lookups]
        assert "active" in lookup_values
        assert "recent" in lookup_values
        assert "old" in lookup_values

    def test_filter_parameter_name(self, admin_request):
        filter_instance = ActivityStatusFilter(
            admin_request, {}, Cart, CartAdmin(Cart, AdminSite())
        )
        assert filter_instance.parameter_name == "activity_status"


@pytest.mark.django_db
class TestTotalItemsFilter:
    def test_filter_parameter_name(self, admin_request):
        filter_instance = TotalItemsFilter(
            admin_request, {}, Cart, CartAdmin(Cart, AdminSite())
        )
        assert filter_instance.parameter_name == "items_quantity_total"

    def _filtered(self, admin_request, params):
        filter_instance = TotalItemsFilter(
            admin_request, dict(params), Cart, CartAdmin(Cart, AdminSite())
        )
        return filter_instance.queryset(admin_request, Cart.objects.all())

    def test_range_bounds_actually_run(self, admin_request):
        """The filter used to raise FieldError the moment it was used.

        `Sum` is an aggregate, not a lookup, so `items__quantity__sum__gte`
        never resolved — and the only test here checked the parameter
        NAME, so nothing ever called `queryset()` with a value.
        """
        # Explicit emails: both factories get-or-create (users by email,
        # carts by user), so two Faker emails that collide made "small" and
        # "big" the same cart with 1 + 9 items.
        small = CartFactory(user=UserAccountFactory(email="small@example.com"))
        CartItemFactory(cart=small, product=ProductFactory(), quantity=1)
        big = CartFactory(user=UserAccountFactory(email="big@example.com"))
        CartItemFactory(cart=big, product=ProductFactory(), quantity=9)

        at_least_five = self._filtered(
            admin_request, {"items_quantity_total_from": "5"}
        )
        assert big in at_least_five
        assert small not in at_least_five

        at_most_four = self._filtered(
            admin_request, {"items_quantity_total_to": "4"}
        )
        assert small in at_most_four
        assert big not in at_most_four

    def test_no_bounds_leaves_the_queryset_alone(self, admin_request):
        cart = CartFactory(user=UserAccountFactory())
        assert cart in self._filtered(admin_request, {})
        assert cart in self._filtered(
            admin_request,
            {"items_quantity_total_from": "", "items_quantity_total_to": ""},
        )

    @pytest.mark.parametrize("bound", ["1,5", "1.5", "1.000"])
    def test_decimal_or_unclear_bound_shows_no_row(self, admin_request, bound):
        cart = CartFactory(user=UserAccountFactory())
        CartItemFactory(cart=cart, product=ProductFactory(), quantity=5)

        result = self._filtered(
            admin_request, {"items_quantity_total_from": bound}
        )
        assert list(result) == []


@pytest.mark.django_db
def test_cart_inline_quantity_refuses_thousands_mark():
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    cart = CartFactory(user=UserAccountFactory())
    item = CartItemFactory(cart=cart, product=ProductFactory(), quantity=2)

    response = submit_change_page(
        client,
        reverse("admin:cart_cart_change", args=[cart.pk]),
        **{"items-0-quantity": "1.000"},
    )

    assert response.status_code == 200
    item.refresh_from_db()
    assert item.quantity == 2
    formset = response.context["inline_admin_formsets"][0].formset
    assert formset.forms[0].errors == {"quantity": [str(THOUSANDS_OR_WHOLE)]}


@pytest.mark.django_db
class TestCartAdmin:
    def test_cart_owner_display_with_user(self, cart_admin):
        user = UserAccountFactory()
        cart = CartFactory(user=user)

        primary, secondary, _initials = cart_admin.cart_owner_display(cart)

        assert primary == (user.full_name or user.username)
        assert secondary == user.email

    def test_cart_owner_display_guest(self, cart_admin):
        cart = CartFactory(user=None)

        primary, secondary, _initials = cart_admin.cart_owner_display(cart)

        assert primary == "Guest"
        assert secondary == f"Cart #{cart.id}"

    def test_cart_type_authenticated(self, cart_admin):
        user = UserAccountFactory()
        cart = CartFactory(user=user)

        value, label = cart_admin.cart_type(cart)

        assert value == "user"
        assert label == "User"

    def test_cart_type_guest(self, cart_admin):
        cart = CartFactory(user=None)

        value, label = cart_admin.cart_type(cart)

        assert value == "guest"
        assert label == "Guest"

    def test_activity_state_active(self, cart_admin):
        recent_time = timezone.now() - timedelta(minutes=30)
        cart = CartFactory()
        Cart.objects.filter(id=cart.id).update(last_activity=recent_time)
        cart.refresh_from_db()

        value, label = cart_admin.activity_state(_annotated(cart_admin, cart))

        assert value == "active"
        assert label == "Active"

    def test_a_cart_idle_for_hours_is_still_active(self, cart_admin):
        """Active is not abandoned: the column used to call a cart
        "Recent" after an hour while the filter still called it active for
        24."""
        cart = CartFactory()
        Cart.objects.filter(id=cart.id).update(
            last_activity=timezone.now() - timedelta(hours=2)
        )
        cart.refresh_from_db()

        value, label = cart_admin.activity_state(_annotated(cart_admin, cart))

        assert value == "active"
        assert label == "Active"

    def test_activity_state_abandoned_past_the_store_setting(self, cart_admin):
        """The column and the "Abandoned Carts" filter share one line:
        ``CART_ABANDONED_HOURS``."""
        cart = CartFactory()
        Cart.objects.filter(id=cart.id).update(
            last_activity=timezone.now() - timedelta(hours=30)
        )
        cart.refresh_from_db()

        value, label = cart_admin.activity_state(_annotated(cart_admin, cart))

        assert value == "abandoned"
        assert label == "Abandoned"
        assert self._filtered_abandoned(cart_admin) == [cart.pk]

    def test_a_cart_inside_the_window_is_not_abandoned_in_either(
        self, cart_admin
    ):
        cart = CartFactory()
        Cart.objects.filter(id=cart.id).update(
            last_activity=timezone.now() - timedelta(hours=20)
        )
        cart.refresh_from_db()

        value, _label = cart_admin.activity_state(_annotated(cart_admin, cart))

        assert value == "active"
        assert self._filtered_abandoned(cart_admin) == []

    def test_the_setting_moves_both_together(self, cart_admin):
        Setting.objects.update_or_create(
            name="CART_ABANDONED_HOURS",
            defaults={"value_type": "int", "value_int": 6},
        )
        cart = CartFactory()
        Cart.objects.filter(id=cart.id).update(
            last_activity=timezone.now() - timedelta(hours=8)
        )
        cart.refresh_from_db()

        value, _label = cart_admin.activity_state(_annotated(cart_admin, cart))

        assert value == "abandoned"
        assert self._filtered_abandoned(cart_admin) == [cart.pk]

    @staticmethod
    def _active_filter(cart_admin, value):
        request = RequestFactory().get("/admin/cart/cart/")
        flt = ActivityStatusFilter(
            request, {"activity_status": [value]}, Cart, cart_admin
        )
        return set(
            flt.queryset(request, Cart.objects.all()).values_list(
                "pk", flat=True
            )
        )

    def test_the_column_and_the_filter_share_one_line(self, cart_admin):
        """What the Activity column calls active is exactly what the
        "Active" filter lists, for any ``CART_ABANDONED_HOURS``."""
        Setting.objects.update_or_create(
            name="CART_ABANDONED_HOURS",
            defaults={"value_type": "int", "value_int": 6},
        )
        carts = {}
        for name, idle in {
            "fresh": timedelta(minutes=10),
            "inside": timedelta(hours=5),
            "past": timedelta(hours=8),
            "week": timedelta(days=3),
            "old": timedelta(days=10),
        }.items():
            cart = CartFactory(user=UserAccountFactory(num_addresses=0))
            Cart.objects.filter(id=cart.id).update(
                last_activity=timezone.now() - idle
            )
            carts[name] = cart.pk

        for name, pk in carts.items():
            cart = Cart.objects.get(pk=pk)
            value, _label = cart_admin.activity_state(
                _annotated(cart_admin, cart)
            )
            in_filter = pk in self._active_filter(cart_admin, "active")
            assert (value == "active") is in_filter, name

        assert self._active_filter(cart_admin, "active") == {
            carts["fresh"],
            carts["inside"],
        }
        assert self._active_filter(cart_admin, "recent") == {
            carts["past"],
            carts["week"],
        }
        assert self._active_filter(cart_admin, "old") == {carts["old"]}

    def test_the_filter_names_the_window_it_uses(self, cart_admin):
        Setting.objects.update_or_create(
            name="CART_ABANDONED_HOURS",
            defaults={"value_type": "int", "value_int": 6},
        )
        request = RequestFactory().get("/admin/cart/cart/")

        lookups = dict(
            ActivityStatusFilter(request, {}, Cart, cart_admin).lookups(
                request, cart_admin
            )
        )

        assert lookups["active"] == "Active (last 6 h)"

    @staticmethod
    def _filtered_abandoned(cart_admin):
        request = RequestFactory().get("/admin/cart/cart/")
        flt = CartTypeFilter(
            request, {"cart_type": ["abandoned"]}, Cart, cart_admin
        )
        return list(
            flt.queryset(request, Cart.objects.all()).values_list(
                "pk", flat=True
            )
        )

    def test_activity_state_abandoned(self, cart_admin):
        old_time = timezone.now() - timedelta(days=10)
        cart = CartFactory()
        Cart.objects.filter(id=cart.id).update(last_activity=old_time)
        cart.refresh_from_db()

        value, label = cart_admin.activity_state(_annotated(cart_admin, cart))

        assert value == "abandoned"
        assert label == "Abandoned"

    def test_items_summary_empty_cart(self, cart_admin):
        cart = CartFactory()

        result = cart_admin.items_summary(cart)

        assert "0 items" in result
        assert "0 unique" in result

    def test_items_summary_with_items(self, cart_admin):
        cart = CartFactory()
        product1 = ProductFactory()
        product2 = ProductFactory()

        CartItemFactory(cart=cart, product=product1, quantity=2)
        CartItemFactory(cart=cart, product=product2, quantity=3)

        result = cart_admin.items_summary(cart)

        assert "5 items" in result
        assert "2 unique" in result

    def test_price_summary(self, cart_admin):
        cart = CartFactory()
        product = ProductFactory(price=Money(10, "EUR"))
        CartItemFactory(cart=cart, product=product, quantity=2)

        result = cart_admin.price_summary(cart)

        assert "€" in result

    def test_cart_summary(self, cart_admin):
        cart = CartFactory()

        result = cart_admin.cart_summary(cart)

        assert "Items:" in result
        assert "Total price:" in result
        assert "VAT:" in result
        assert "Last activity:" in result
        assert "Created:" in result

    def test_financial_summary(self, cart_admin):
        cart = CartFactory()

        result = cart_admin.financial_summary(cart)

        assert "Final total:" in result
        assert "VAT:" in result
        assert "Savings:" in result


@pytest.mark.django_db
class TestCartItemInline:
    def test_product_display_with_product(self, cart_item_inline):
        product = ProductFactory()
        cart_item = CartItemFactory(product=product)

        result = cart_item_inline.product_display(cart_item)

        assert str(product.id) in result

    def test_unit_price_display_with_discount(self, cart_item_inline):
        cart_item = Mock()
        cart_item.price = Money(10, "EUR")
        cart_item.final_price = Money(8, "EUR")

        result = cart_item_inline.unit_price_display(cart_item)

        assert "10" in result
        assert "8" in result

    def test_unit_price_display_without_discount(self, cart_item_inline):
        cart_item = Mock()
        cart_item.price = Money(10, "EUR")
        cart_item.final_price = Money(10, "EUR")

        result = cart_item_inline.unit_price_display(cart_item)

        assert "10" in result
        assert "→" not in result

    def test_unit_price_display_no_attributes(self, cart_item_inline):
        cart_item = Mock(spec=[])

        result = cart_item_inline.unit_price_display(cart_item)

        assert result == "-"

    def test_total_price_display(self, cart_item_inline):
        cart_item = Mock()
        cart_item.total_price = Money(20, "EUR")

        result = cart_item_inline.total_price_display(cart_item)

        assert "20" in result

    def test_total_price_display_no_attribute(self, cart_item_inline):
        cart_item = Mock(spec=[])

        result = cart_item_inline.total_price_display(cart_item)

        assert result == "-"

    def test_discount_info_with_discount(self, cart_item_inline):
        cart_item = Mock()
        cart_item.discount_percent = 15

        result = cart_item_inline.discount_info(cart_item)

        assert result == "-15%"

    def test_discount_info_without_discount(self, cart_item_inline):
        cart_item = Mock()
        cart_item.discount_percent = 0

        result = cart_item_inline.discount_info(cart_item)

        assert result == ""

    def test_discount_info_no_attribute(self, cart_item_inline):
        cart_item = Mock(spec=[])

        result = cart_item_inline.discount_info(cart_item)

        assert result == ""


@pytest.mark.django_db
class TestCartItemAdmin:
    def test_cannot_add_to_a_full_cart(
        self, settings, cart_item_admin, admin_request
    ):
        settings.CART_MAX_LINES = 2
        cart = Cart.objects.create()
        for product in ProductFactory.create_batch(2):
            CartItemFactory(cart=cart, product=product)
        form = cart_item_admin.get_form(admin_request)(
            data={
                "cart": cart.pk,
                "product": ProductFactory().pk,
                "quantity": 1,
            }
        )
        assert not form.is_valid()
        assert form.errors.as_data()["cart"][0].code == "cart_line_limit"
        # Staff read it, about a customer's cart.
        assert form.errors["cart"] == [
            "A cart can hold up to 2 different products."
        ]

    @pytest.mark.parametrize("room", [0, 1])
    def test_a_line_moves_only_to_a_cart_with_room(
        self, settings, cart_item_admin, admin_request, room
    ):
        settings.CART_MAX_LINES = 1 + room
        full, line = (
            CartItemFactory(
                cart=Cart.objects.create(), product=ProductFactory()
            )
            for _ in range(2)
        )
        form = cart_item_admin.get_form(admin_request, line)(
            data={
                "cart": full.cart.pk,
                "product": line.product.pk,
                "quantity": line.quantity,
            },
            instance=line,
        )

        assert form.is_valid() is bool(room)

    def test_a_line_of_a_full_cart_is_saved_in_it(
        self, settings, cart_item_admin, admin_request
    ):
        settings.CART_MAX_LINES = 1
        line = CartItemFactory(cart=Cart.objects.create())
        form = cart_item_admin.get_form(admin_request, line)(
            data={
                "cart": line.cart.pk,
                "product": line.product.pk,
                "quantity": 1,
            },
            instance=line,
        )

        assert form.is_valid(), form.errors

    def test_cart_info_display(self, cart_item_admin):
        user = UserAccountFactory()
        cart = CartFactory(user=user)
        item = CartItemFactory(cart=cart)

        result = cart_item_admin.cart_info(item)

        expected_name = user.full_name or user.username
        assert expected_name in result
        assert f"Cart #{cart.id}" in result

    def test_product_display(self, cart_item_admin):
        product = ProductFactory()
        item = CartItemFactory(product=product)

        result = cart_item_admin.product_display(item)

        assert str(product.id) in result

    def test_quantity_display(self, cart_item_admin):
        item = CartItemFactory(quantity=5)

        result = cart_item_admin.quantity_display(item)

        assert result == "x5"

    def test_pricing_info(self, cart_item_admin):
        product = ProductFactory(price=Money(15, "EUR"))
        item = CartItemFactory(product=product, quantity=3)

        result = cart_item_admin.pricing_info(item)

        assert "€" in result

    def test_discount_display_with_discount(self, cart_item_admin):
        item = Mock()
        item.discount_percent = 20

        result = cart_item_admin.discount_display(item)

        assert result == "-20%"

    def test_discount_display_without_discount(self, cart_item_admin):
        item = Mock()
        item.discount_percent = 0

        result = cart_item_admin.discount_display(item)

        assert result == ""

    @patch.object(CartItemAdmin, "message_user")
    def test_increase_quantity_action_basic(
        self, mock_message_user, cart_item_admin, admin_request
    ):
        item = CartItemFactory(quantity=2)
        queryset = CartItem.objects.filter(id=item.id)

        cart_item_admin.increase_quantity(admin_request, queryset)

        item.refresh_from_db()
        assert item.quantity == 3
        mock_message_user.assert_called_once()

    @patch.object(CartItemAdmin, "message_user")
    def test_decrease_quantity_action_basic(
        self, mock_message_user, cart_item_admin, admin_request
    ):
        item = CartItemFactory(quantity=3)
        queryset = CartItem.objects.filter(id=item.id)

        cart_item_admin.decrease_quantity(admin_request, queryset)

        item.refresh_from_db()
        assert item.quantity == 2
        mock_message_user.assert_called_once()

    @patch.object(CartItemAdmin, "message_user")
    def test_remove_from_cart_action_basic(
        self, mock_message_user, cart_item_admin, admin_request
    ):
        item = CartItemFactory()
        item_id = item.id
        queryset = CartItem.objects.filter(id=item_id)

        cart_item_admin.remove_from_cart(admin_request, queryset)

        assert not CartItem.objects.filter(id=item_id).exists()
        mock_message_user.assert_called_once()


@pytest.mark.django_db
class TestALineIsSavedInTheOrderOfTheOtherWriters:
    """A shopper's request locks the cart, then the line; the page took them
    the other way round, and each waited for the other."""

    @pytest.mark.parametrize("moved", [False, True])
    def test_its_carts_are_locked_before_it(self, moved):
        first, second = (
            CartFactory(user=UserAccountFactory(), num_cart_items=0),
            CartFactory(user=UserAccountFactory(), num_cart_items=0),
        )
        assert first != second
        line = CartItemFactory(cart=second, product=ProductFactory(stock=9))
        client = Client()
        client.force_login(
            UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
        )

        with CaptureQueriesContext(connection) as queries:
            response = submit_change_page(
                client,
                reverse("admin:cart_cartitem_change", args=[line.pk]),
                cart=(first if moved else second).pk,
            )

        assert response.status_code == 302, response.context_data["errors"]
        line.refresh_from_db()
        assert line.cart == (first if moved else second)
        locks = [q["sql"] for q in queries if " FOR " in q["sql"]]
        assert 'FROM "cart_cart"' in locks[0]
        assert "ORDER BY 1 ASC" in locks[0], locks
        asked = re.search(r"IN \(([\d, ]+)\)", locks[0])[1]
        assert {int(pk) for pk in asked.split(",")} == (
            {first.pk, second.pk} if moved else {second.pk}
        )
        assert 'FROM "cart_cartitem"' in locks[1]

    @pytest.mark.parametrize(
        ("page", "post", "units"),
        [
            ("delete", {"post": "yes"}, None),
            ("changelist", {"action": "delete_selected", "post": "yes"}, None),
            ("changelist", {"action": "remove_from_cart"}, None),
            ("changelist", {"action": "increase_quantity"}, 4),
            ("changelist", {"action": "decrease_quantity"}, 2),
        ],
        ids=lambda value: (
            value.get("action", "") if isinstance(value, dict) else None
        ),
    )
    def test_its_cart_is_locked_before_staff_write_it(self, page, post, units):
        line = CartItemFactory(
            cart=CartFactory(user=UserAccountFactory(), num_cart_items=0),
            product=ProductFactory(),
            quantity=3,
        )
        client = Client()
        client.force_login(
            UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
        )
        address = reverse(
            f"admin:cart_cartitem_{page}",
            args=[line.pk] if page == "delete" else [],
        )

        with CaptureQueriesContext(connection) as queries:
            response = client.post(
                address, {**post, "_selected_action": [line.pk]}
            )

        assert response.status_code == 302
        left = CartItem.objects.filter(pk=line.pk).values_list(
            "quantity", flat=True
        )
        assert list(left) == ([] if units is None else [units])
        taken = [
            sql
            for sql in (query["sql"] for query in queries)
            if " FOR UPDATE" in sql
            or sql.startswith(
                ('UPDATE "cart_cartitem"', 'DELETE FROM "cart_cartitem"')
            )
        ]
        assert len(taken) == 2, taken
        assert f'"cart_cart"."id" IN ({line.cart_id})' in taken[0], taken


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("action", "units"),
    [
        ("increase_quantity", 4),
        ("decrease_quantity", 2),
        ("remove_from_cart", None),
        ("delete_selected", None),
    ],
)
def test_staff_write_only_the_lines_their_selection_named(action, units):
    """ "Select all" names lines by a query, not by ids. One that joins them
    once the carts are locked is in a cart that is not: it is left alone."""
    product = ProductFactory()
    named, other = (
        CartFactory(user=UserAccountFactory(), num_cart_items=0),
        CartFactory(user=UserAccountFactory(), num_cart_items=0),
    )
    line = CartItemFactory(cart=named, product=product, quantity=3)
    locked: list[str] = []
    added: list[int] = []
    failures: list[BaseException] = []

    def add() -> None:
        item = CartItem.objects.create(cart=other, product=product, quantity=3)
        added.append(item.pk)

    def add_once_the_locks_are_checked(execute, sql, params, many, context):
        # The savepoint the carts were locked under is kept once no line has
        # moved (``Cart.lock_carts_of``).
        if locked and sql.startswith("RELEASE SAVEPOINT") and not added:
            in_thread(add, failures).finish(timeout=30)
        if 'FROM "cart_cart"' in sql and " FOR UPDATE" in sql:
            locked.append(sql)
        return execute(sql, params, many, context)

    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )

    with connection.execute_wrapper(add_once_the_locks_are_checked):
        response = client.post(
            reverse("admin:cart_cartitem_changelist"),
            {
                "action": action,
                "_selected_action": [line.pk],
                "select_across": "1",
                "post": "yes",
            },
        )

    assert response.status_code == 302
    assert not failures, failures
    kept = {} if units is None else {line.pk: units}
    assert dict(CartItem.objects.values_list("pk", "quantity")) == {
        **kept,
        added[0]: 3,
    }
