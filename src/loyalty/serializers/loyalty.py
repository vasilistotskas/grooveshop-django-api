from rest_framework import serializers

from core.api.url_field import WebURLField
from loyalty import descriptions
from loyalty.models.transaction import PointsTransaction
from loyalty.serializers.tier import LoyaltyTierSerializer


class LoyaltySummarySerializer(serializers.Serializer):
    """Serializer for the user's loyalty summary response.

    Returns computed loyalty data: balance, XP, level, tier, and progress.
    """

    points_balance = serializers.IntegerField(
        read_only=True,
        help_text="Current spendable points balance.",
    )
    total_xp = serializers.IntegerField(
        read_only=True,
        help_text="Cumulative experience points.",
    )
    level = serializers.IntegerField(
        read_only=True,
        help_text="Current level computed from total_xp.",
    )
    tier = LoyaltyTierSerializer(
        read_only=True,
        allow_null=True,
        help_text="Current loyalty tier with translations, or null if none.",
    )
    points_to_next_tier = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="XP points needed to reach the next tier, or null if at highest.",
    )


class ReadingStreakSerializer(serializers.Serializer):
    days = serializers.IntegerField()
    longest = serializers.IntegerField()
    grace_used = serializers.IntegerField()
    completed = serializers.BooleanField()
    read_today = serializers.BooleanField()
    show_badge = serializers.BooleanField()
    target = serializers.IntegerField()
    grace_days = serializers.IntegerField()
    points = serializers.IntegerField()
    # Null: the store named no badge, so there is none to switch on.
    badge = serializers.CharField(allow_null=True)


class BadgePreferenceSerializer(serializers.Serializer):
    show_badge = serializers.BooleanField()


class CustomerLoyaltySummarySerializer(LoyaltySummarySerializer):
    # Reading activity is private to the customer, outside the agent scope.
    streak = ReadingStreakSerializer(read_only=True, allow_null=True)


class ReferralSummarySerializer(serializers.Serializer):
    """The signed-in shopper's referral code and what it has earned.

    Counts only: who the friends are is theirs to tell.
    """

    code = serializers.CharField(
        read_only=True,
        help_text="The shopper's own referral code. It never changes.",
    )
    share_url = WebURLField(
        read_only=True,
        help_text="The store's sign-up page with the code in its ref "
        "parameter, in the language of the request.",
    )
    rewarded_friends = serializers.IntegerField(
        read_only=True,
        help_text="How many friends the shopper has points from. A friend "
        "whose points were all taken back after a refund is not counted.",
    )
    points_earned = serializers.IntegerField(
        read_only=True,
        help_text="The points those friends earned the shopper, less what "
        "was taken back.",
    )


class PointsTransactionSerializer(
    serializers.ModelSerializer[PointsTransaction]
):
    """Serializer for points transaction history records."""

    description = serializers.SerializerMethodField()

    class Meta:
        model = PointsTransaction
        fields = (
            "id",
            "points",
            "transaction_type",
            "reference_order",
            "description",
            "created_at",
        )
        read_only_fields = (
            "id",
            "points",
            "transaction_type",
            "reference_order",
            "description",
            "created_at",
        )

    def get_description(self, transaction: PointsTransaction) -> str:
        """What the points are for, in the language of the request. A
        reason staff typed is shown as they typed it."""
        if transaction.created_by_id is not None:
            return transaction.description
        return descriptions.localized(transaction.description)


class RedeemPointsRequestSerializer(serializers.Serializer):
    """Serializer for validating a points redemption request."""

    points_amount = serializers.IntegerField(
        min_value=1,
        help_text="Number of points to redeem. Must be a positive integer.",
    )
    currency = serializers.ChoiceField(
        choices=[("EUR", "EUR"), ("USD", "USD")],
        help_text="Currency for the monetary discount (EUR or USD).",
    )
    order_id = serializers.IntegerField(
        min_value=1,
        help_text="Order ID to associate the redemption with. "
        "Used to cap the discount to the order's products total.",
    )


class RedeemPointsResponseSerializer(serializers.Serializer):
    """Serializer for the points redemption response."""

    discount_amount = serializers.DecimalField(
        max_digits=11,
        decimal_places=2,
        read_only=True,
        help_text="Monetary discount value in the requested currency.",
    )
    currency = serializers.CharField(
        read_only=True,
        help_text="Currency of the discount.",
    )
    points_redeemed = serializers.IntegerField(
        read_only=True,
        help_text="Number of points that were redeemed.",
    )
    remaining_balance = serializers.IntegerField(
        read_only=True,
        help_text="User's points balance after redemption.",
    )


class ProductPointsSerializer(serializers.Serializer):
    """Serializer for product points preview response."""

    product_id = serializers.IntegerField(
        read_only=True,
        help_text="ID of the product.",
    )
    potential_points = serializers.IntegerField(
        read_only=True,
        help_text="Points the user would earn by purchasing this product.",
    )
    tier_multiplier_applied = serializers.BooleanField(
        read_only=True,
        help_text="Whether the user's tier multiplier was applied to the calculation.",
    )
