"""Unit tests for Loyalty API endpoints.

Tests cover:
- Summary response structure (GET /api/v1/loyalty/summary)
- Transactions pagination and filtering (GET /api/v1/loyalty/transactions)
- Redeem validation: insufficient balance, disabled system (POST /api/v1/loyalty/redeem)
- Product points preview (GET /api/v1/loyalty/product/<pk>/points)
- Points preview for several products (GET /api/v1/loyalty/product/points)

Requirements: 10.1, 10.2, 10.3, 10.4
"""

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from djmoney.money import Money
from rest_framework import status
from rest_framework.test import APIClient

from loyalty.enum import TransactionType
from loyalty.models.tier import LoyaltyTier, LoyaltyTierTranslation
from loyalty.models.transaction import PointsTransaction
from loyalty.services import LoyaltyService
from order.enum.status import OrderStatus
from order.factories.item import OrderItemFactory
from order.factories.order import OrderFactory
from product.factories.product import ProductFactory
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _store_runs_the_programme(db):
    """The store has loyalty switched on; a test that patches
    ``Setting.get`` decides for itself."""
    switch_store_settings(LOYALTY_ENABLED=True)


def _mock_settings_enabled(key, default=None):
    """Mock Setting.get() with loyalty system enabled and sensible defaults."""
    settings_map = {
        "LOYALTY_ENABLED": True,
        "LOYALTY_POINTS_FACTOR": Decimal("1.0"),
        "LOYALTY_XP_PER_LEVEL": 1000,
        "LOYALTY_PRICE_BASIS": "final_price",
        "LOYALTY_TIER_MULTIPLIER_ENABLED": False,
        "LOYALTY_REDEMPTION_RATIO_EUR": Decimal("100.0"),
        "LOYALTY_REDEMPTION_RATIO_USD": Decimal("100.0"),
    }
    return settings_map.get(key, default)


def _mock_settings_disabled(key, default=None):
    """Mock Setting.get() with loyalty system disabled."""
    settings_map = {
        "LOYALTY_ENABLED": False,
    }
    return settings_map.get(key, default)


def _create_tier(
    required_level: int, multiplier: str = "1.00", name: str = "Bronze"
):
    """Create a LoyaltyTier with an English translation."""
    tier = LoyaltyTier.objects.create(
        required_level=required_level,
        points_multiplier=Decimal(multiplier),
    )
    LoyaltyTierTranslation.objects.create(
        master=tier,
        language_code="en",
        name=name,
        description=f"{name} tier",
    )
    return tier


# ===========================================================================
# 1. Summary endpoint — GET /api/v1/loyalty/summary
# Validates: Requirement 10.1
# ===========================================================================


@pytest.mark.django_db
class TestSummaryEndpoint:
    """Test the loyalty summary endpoint response structure and data."""

    def test_summary_returns_expected_fields(self):
        """Summary response contains all required fields."""
        user = UserAccountFactory(num_addresses=0)
        client = APIClient()
        client.force_authenticate(user=user)

        with (
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
        ):
            response = client.get("/api/v1/loyalty/summary")

        assert response.status_code == status.HTTP_200_OK
        data = response.data
        # response.data uses snake_case; camelCase conversion happens at renderer level
        assert "points_balance" in data
        assert "total_xp" in data
        assert "level" in data
        assert "tier" in data
        assert "points_to_next_tier" in data

    def test_summary_returns_correct_balance(self):
        """Summary reflects the user's actual points balance."""
        user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user,
            points=200,
            transaction_type=TransactionType.EARN,
            description="Test earn",
        )
        PointsTransaction.objects.create(
            user=user,
            points=-50,
            transaction_type=TransactionType.REDEEM,
            description="Test redeem",
        )

        client = APIClient()
        client.force_authenticate(user=user)

        with (
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
        ):
            response = client.get("/api/v1/loyalty/summary")

        assert response.status_code == status.HTTP_200_OK
        assert response.data["points_balance"] == 150

    def test_summary_with_tier(self):
        """Summary includes tier data when user qualifies for a tier."""
        tier = _create_tier(required_level=1, multiplier="1.50", name="Silver")
        user = UserAccountFactory(num_addresses=0, total_xp=2000)
        user.loyalty_tier = tier
        user.save(update_fields=["loyalty_tier"])

        client = APIClient()
        client.force_authenticate(user=user)

        with (
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
        ):
            response = client.get("/api/v1/loyalty/summary")

        assert response.status_code == status.HTTP_200_OK
        assert response.data["tier"] is not None
        assert response.data["level"] == 3  # 1 + floor(2000/1000)

    def test_summary_tier_null_when_no_tier(self):
        """Summary returns null tier when user has no qualifying tier."""
        user = UserAccountFactory(num_addresses=0, total_xp=0)

        client = APIClient()
        client.force_authenticate(user=user)

        with (
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
        ):
            response = client.get("/api/v1/loyalty/summary")

        assert response.status_code == status.HTTP_200_OK
        assert response.data["tier"] is None


# ===========================================================================
# 2. Transactions endpoint — GET /api/v1/loyalty/transactions
# Validates: Requirement 10.2
# ===========================================================================


@pytest.mark.django_db
class TestTransactionsEndpoint:
    """Test the transactions endpoint pagination and filtering."""

    def test_transactions_returns_paginated_list(self):
        """Transactions endpoint returns a paginated response."""
        user = UserAccountFactory(num_addresses=0)
        for i in range(3):
            PointsTransaction.objects.create(
                user=user,
                points=10 * (i + 1),
                transaction_type=TransactionType.EARN,
                description=f"Earn #{i + 1}",
            )

        client = APIClient()
        client.force_authenticate(user=user)

        response = client.get("/api/v1/loyalty/transactions")

        assert response.status_code == status.HTTP_200_OK
        # Paginated response has results key
        assert "results" in response.data
        assert len(response.data["results"]) == 3

    def test_transactions_filtered_by_type(self):
        """Transactions can be filtered by transaction_type."""
        user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user,
            points=100,
            transaction_type=TransactionType.EARN,
            description="Earn",
        )
        PointsTransaction.objects.create(
            user=user,
            points=-30,
            transaction_type=TransactionType.REDEEM,
            description="Redeem",
        )
        PointsTransaction.objects.create(
            user=user,
            points=50,
            transaction_type=TransactionType.BONUS,
            description="Bonus",
        )

        client = APIClient()
        client.force_authenticate(user=user)

        response = client.get(
            "/api/v1/loyalty/transactions",
            {"transaction_type": "EARN"},
        )

        assert response.status_code == status.HTTP_200_OK
        results = response.data["results"]
        assert len(results) == 1
        assert results[0]["transaction_type"] == "EARN"

    def test_transactions_only_shows_own(self):
        """Users only see their own transactions, not other users'."""
        user = UserAccountFactory(num_addresses=0)
        other_user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user,
            points=100,
            transaction_type=TransactionType.EARN,
            description="My earn",
        )
        PointsTransaction.objects.create(
            user=other_user,
            points=200,
            transaction_type=TransactionType.EARN,
            description="Other earn",
        )

        client = APIClient()
        client.force_authenticate(user=user)

        response = client.get("/api/v1/loyalty/transactions")

        assert response.status_code == status.HTTP_200_OK
        results = response.data["results"]
        assert len(results) == 1
        assert results[0]["points"] == 100


# ===========================================================================
# 3. Redeem endpoint — POST /api/v1/loyalty/redeem
# Validates: Requirement 10.3
# ===========================================================================


@pytest.mark.django_db
class TestRedeemEndpoint:
    """Test the redeem endpoint validation and success cases."""

    def test_redeem_success(self):
        """Successful redemption returns discount and remaining balance."""
        user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user,
            points=500,
            transaction_type=TransactionType.EARN,
            description="Test earn",
        )

        # Create an order with a known items total (100 EUR > 2 EUR discount)
        order = OrderFactory(
            user=user, num_order_items=0, status=OrderStatus.PENDING
        )
        OrderItemFactory(
            order=order,
            price=Money(Decimal("100.00"), "EUR"),
            quantity=1,
        )

        client = APIClient()
        client.force_authenticate(user=user)

        with patch(
            "extra_settings.models.Setting.get",
            side_effect=_mock_settings_enabled,
        ):
            response = client.post(
                "/api/v1/loyalty/redeem",
                {
                    "points_amount": 200,
                    "currency": "EUR",
                    "order_id": order.id,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.data
        assert data["points_redeemed"] == 200
        assert data["currency"] == "EUR"
        assert Decimal(str(data["discount_amount"])) == Decimal("2.00")
        assert data["remaining_balance"] == 300

    def test_redeem_refused_in_another_currency_than_the_orders(self):
        """A discount is stamped in the order's currency, never the
        client's: another one would be subtracted as the same number."""
        user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user,
            points=500,
            transaction_type=TransactionType.EARN,
            description="Test earn",
        )
        order = OrderFactory(
            user=user, num_order_items=0, status=OrderStatus.PENDING
        )
        OrderItemFactory(
            order=order,
            price=Money(Decimal("100.00"), "EUR"),
            quantity=1,
        )
        client = APIClient()
        client.force_authenticate(user=user)

        with patch(
            "extra_settings.models.Setting.get",
            side_effect=_mock_settings_enabled,
        ):
            response = client.post(
                "/api/v1/loyalty/redeem",
                {
                    "points_amount": 200,
                    "currency": "USD",
                    "order_id": order.id,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "currency_mismatch"
        order.refresh_from_db()
        assert order.loyalty_discount.amount == 0
        assert not PointsTransaction.objects.filter(
            user=user, transaction_type=TransactionType.REDEEM
        ).exists()

    def test_redeem_rejected_on_non_pending_order(self):
        """Redemption is refused once the order has left the pending state."""
        user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user,
            points=500,
            transaction_type=TransactionType.EARN,
            description="Test earn",
        )
        order = OrderFactory(
            user=user, num_order_items=0, status=OrderStatus.COMPLETED
        )
        OrderItemFactory(
            order=order, price=Money(Decimal("100.00"), "EUR"), quantity=1
        )

        client = APIClient()
        client.force_authenticate(user=user)
        with patch(
            "extra_settings.models.Setting.get",
            side_effect=_mock_settings_enabled,
        ):
            response = client.post(
                "/api/v1/loyalty/redeem",
                {"points_amount": 200, "currency": "EUR", "order_id": order.id},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not PointsTransaction.objects.filter(
            user=user, transaction_type=TransactionType.REDEEM
        ).exists()

    def test_redeem_rejected_when_already_redeemed(self):
        """A second redemption against the same order is refused."""
        user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user,
            points=500,
            transaction_type=TransactionType.EARN,
            description="Test earn",
        )
        order = OrderFactory(
            user=user, num_order_items=0, status=OrderStatus.PENDING
        )
        OrderItemFactory(
            order=order, price=Money(Decimal("100.00"), "EUR"), quantity=1
        )
        # An existing redemption for this order.
        PointsTransaction.objects.create(
            user=user,
            points=-100,
            transaction_type=TransactionType.REDEEM,
            reference_order=order,
            description="Already redeemed",
        )

        client = APIClient()
        client.force_authenticate(user=user)
        with patch(
            "extra_settings.models.Setting.get",
            side_effect=_mock_settings_enabled,
        ):
            response = client.post(
                "/api/v1/loyalty/redeem",
                {"points_amount": 200, "currency": "EUR", "order_id": order.id},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # Still only the single pre-existing redemption.
        assert (
            PointsTransaction.objects.filter(
                user=user, transaction_type=TransactionType.REDEEM
            ).count()
            == 1
        )

    def test_redeem_refuses_points_worth_less_than_a_cent(self):
        """The refusal keeps the loyalty program's own code."""
        user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user, points=50, transaction_type=TransactionType.EARN
        )
        order = OrderFactory(
            user=user, num_order_items=0, status=OrderStatus.PENDING
        )
        OrderItemFactory(
            order=order, price=Money(Decimal("100.00"), "EUR"), quantity=1
        )
        client = APIClient()
        client.force_authenticate(user=user)

        with patch(
            "extra_settings.models.Setting.get",
            side_effect=lambda key, default=None: {
                "LOYALTY_ENABLED": True,
                "LOYALTY_REDEMPTION_RATIO_EUR": 1000.0,
            }.get(key, default),
        ):
            response = client.post(
                "/api/v1/loyalty/redeem",
                {"points_amount": 4, "currency": "EUR", "order_id": order.id},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "loyalty_redemption_too_small"
        assert LoyaltyService.get_user_balance(user) == 50

    def test_redeem_is_capped_at_the_goods_after_the_orders_promotion(self):
        """100.00 of goods less a 90.00 promotion leave 10.00: points may
        take those, never the delivery or a fee beyond them."""
        user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user, points=10_000, transaction_type=TransactionType.EARN
        )
        order = OrderFactory(
            user=user,
            num_order_items=0,
            status=OrderStatus.PENDING,
            discount_amount=Money(Decimal("90.00"), "EUR"),
        )
        OrderItemFactory(
            order=order, price=Money(Decimal("100.00"), "EUR"), quantity=1
        )
        client = APIClient()
        client.force_authenticate(user=user)

        def redeem(points: int):
            with patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ):
                return client.post(
                    "/api/v1/loyalty/redeem",
                    {
                        "points_amount": points,
                        "currency": "EUR",
                        "order_id": order.id,
                    },
                    format="json",
                )

        # 100 points a euro (``_mock_settings_enabled``).
        too_many = redeem(5000)
        within = redeem(1000)

        assert too_many.status_code == status.HTTP_400_BAD_REQUEST
        assert within.status_code == status.HTTP_200_OK, within.content

    def test_redeem_insufficient_balance(self):
        """Redemption with insufficient balance returns 400."""
        user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user,
            points=50,
            transaction_type=TransactionType.EARN,
            description="Test earn",
        )

        order = OrderFactory(
            user=user, num_order_items=0, status=OrderStatus.PENDING
        )
        OrderItemFactory(
            order=order,
            price=Money(Decimal("100.00"), "EUR"),
            quantity=1,
        )

        client = APIClient()
        client.force_authenticate(user=user)

        with patch(
            "extra_settings.models.Setting.get",
            side_effect=_mock_settings_enabled,
        ):
            response = client.post(
                "/api/v1/loyalty/redeem",
                {
                    "points_amount": 100,
                    "currency": "EUR",
                    "order_id": order.id,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_redeem_disabled_system(self):
        """With the programme switched off the route is gone (404), as
        with the plan flag off."""
        user = UserAccountFactory(num_addresses=0)
        PointsTransaction.objects.create(
            user=user,
            points=500,
            transaction_type=TransactionType.EARN,
            description="Test earn",
        )

        order = OrderFactory(
            user=user, num_order_items=0, status=OrderStatus.PENDING
        )
        OrderItemFactory(
            order=order,
            price=Money(Decimal("100.00"), "EUR"),
            quantity=1,
        )

        client = APIClient()
        client.force_authenticate(user=user)

        with patch(
            "extra_settings.models.Setting.get",
            side_effect=_mock_settings_disabled,
        ):
            response = client.post(
                "/api/v1/loyalty/redeem",
                {
                    "points_amount": 100,
                    "currency": "EUR",
                    "order_id": order.id,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_redeem_invalid_currency_rejected_by_serializer(self):
        """Redemption with invalid currency is rejected by serializer validation."""
        user = UserAccountFactory(num_addresses=0)

        client = APIClient()
        client.force_authenticate(user=user)

        response = client.post(
            "/api/v1/loyalty/redeem",
            {"points_amount": 100, "currency": "GBP", "order_id": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


# ===========================================================================
# 4. Product points endpoint — GET /api/v1/loyalty/product/<pk>/points
# Validates: Requirement 10.4
# ===========================================================================


@pytest.mark.django_db
class TestProductPointsEndpoint:
    """Test the product points preview endpoint."""

    def test_product_points_returns_expected_fields(self):
        """Product points response contains productId, potentialPoints, tierMultiplierApplied."""
        user = UserAccountFactory(num_addresses=0)
        product = ProductFactory()

        client = APIClient()
        client.force_authenticate(user=user)

        with (
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
        ):
            response = client.get(
                f"/api/v1/loyalty/product/{product.pk}/points"
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.data
        assert "product_id" in data
        assert "potential_points" in data
        assert "tier_multiplier_applied" in data
        assert data["product_id"] == product.pk

    def test_product_points_no_tier_multiplier(self):
        """Without a tier, tierMultiplierApplied is false."""
        user = UserAccountFactory(num_addresses=0)
        product = ProductFactory()

        client = APIClient()
        client.force_authenticate(user=user)

        with (
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
        ):
            response = client.get(
                f"/api/v1/loyalty/product/{product.pk}/points"
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["tier_multiplier_applied"] is False

    def test_product_points_nonexistent_product(self):
        """Requesting points for a nonexistent product returns 404."""
        user = UserAccountFactory(num_addresses=0)

        client = APIClient()
        client.force_authenticate(user=user)

        with (
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
            patch(
                "extra_settings.models.Setting.get",
                side_effect=_mock_settings_enabled,
            ),
        ):
            response = client.get("/api/v1/loyalty/product/999999/points")

        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
class TestProductsPointsEndpoint:
    """One request for every product of a cart."""

    url = "/api/v1/loyalty/product/points"

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _get(self, user, product_ids, settings=_mock_settings_enabled):
        query = ",".join(str(pk) for pk in product_ids)
        with patch("extra_settings.models.Setting.get", side_effect=settings):
            return self._client(user).get(self.url, {"productIds": query})

    def _single(self, user, product, settings=_mock_settings_enabled):
        with patch("extra_settings.models.Setting.get", side_effect=settings):
            return self._client(user).get(
                f"/api/v1/loyalty/product/{product.pk}/points"
            )

    def test_matches_the_single_product_preview(self):
        user = UserAccountFactory(num_addresses=0)
        products = sorted(
            ProductFactory.create_batch(3, points=7), key=lambda p: p.pk
        )

        response = self._get(user, [p.pk for p in reversed(products)])

        assert response.status_code == status.HTTP_200_OK
        assert response.data == [
            self._single(user, product).data for product in products
        ]

    def test_applies_the_customer_tier(self):
        tier = _create_tier(required_level=1, multiplier="2.00")
        user = UserAccountFactory(num_addresses=0)
        user.loyalty_tier = tier
        user.save(update_fields=["loyalty_tier"])
        product = ProductFactory(points=0)
        switch_store_settings(LOYALTY_TIER_MULTIPLIER_ENABLED=True)

        def tiered(key, default=None):
            if key == "LOYALTY_TIER_MULTIPLIER_ENABLED":
                return True
            return _mock_settings_enabled(key, default)

        response = self._get(user, [product.pk], settings=tiered)

        assert response.status_code == status.HTTP_200_OK
        assert response.data[0]["tier_multiplier_applied"] is True
        assert response.data == [
            self._single(user, product, settings=tiered).data
        ]

    def test_leaves_out_a_product_that_does_not_exist(self):
        user = UserAccountFactory(num_addresses=0)
        product = ProductFactory()

        response = self._get(user, [product.pk, 999999])

        assert response.status_code == status.HTTP_200_OK
        assert [row["product_id"] for row in response.data] == [product.pk]

    @pytest.mark.parametrize(
        "product_ids",
        [[], ["x"], [0], [-3], list(range(1, 102))],
        ids=["empty", "not-a-number", "zero", "negative", "over-the-cap"],
    )
    def test_rejects_a_bad_id_list(self, product_ids):
        user = UserAccountFactory(num_addresses=0)

        response = self._get(user, product_ids)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "productIds" in response.json()["fields"]

    def test_over_the_cap_keeps_the_endpoint_code(self):
        user = UserAccountFactory(num_addresses=0)

        response = self._get(user, list(range(1, 102)))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["fields"]["productIds"][0]["code"] == (
            "invalid_product_ids"
        )

    def test_rejects_a_missing_id_list(self):
        user = UserAccountFactory(num_addresses=0)

        with patch(
            "extra_settings.models.Setting.get",
            side_effect=_mock_settings_enabled,
        ):
            response = self._client(user).get(self.url)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_accepts_the_cap(self):
        user = UserAccountFactory(num_addresses=0)
        product = ProductFactory()

        response = self._get(user, [product.pk, *range(10**6, 10**6 + 99)])

        assert response.status_code == status.HTTP_200_OK
        assert [row["product_id"] for row in response.data] == [product.pk]

    def test_queries_stay_flat_in_the_number_of_products(self):
        tier = _create_tier(required_level=1, multiplier="1.50")
        user = UserAccountFactory(num_addresses=0)
        user.loyalty_tier = tier
        user.save(update_fields=["loyalty_tier"])
        products = ProductFactory.create_batch(5)

        def count(ids):
            with CaptureQueriesContext(connection) as ctx:
                response = self._get(user, ids)
            assert response.status_code == status.HTTP_200_OK
            assert len(response.data) == len(ids)
            return len(ctx.captured_queries)

        one = count([products[0].pk])
        five = count([p.pk for p in products])

        assert one == five

    def test_store_with_the_programme_off_answers_404(self):
        switch_store_settings(LOYALTY_ENABLED=False)
        user = UserAccountFactory(num_addresses=0)

        response = self._client(user).get(
            self.url, {"productIds": str(ProductFactory().pk)}
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("method", "name", "kwargs"),
    [
        ("get", "loyalty:loyalty-summary", {}),
        ("get", "loyalty:loyalty-transactions", {}),
        ("post", "loyalty:loyalty-redeem", {}),
        ("get", "loyalty:loyalty-product-points", {"pk": 1}),
        ("get", "loyalty:loyalty-products-points", {}),
    ],
)
def test_member_endpoints_refuse_anonymous_callers(method, name, kwargs):
    response = getattr(APIClient(), method)(reverse(name, kwargs=kwargs))

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
