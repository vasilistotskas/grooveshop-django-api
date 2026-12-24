from django.urls import path

from giftcard.views import GiftCardViewSet, GiftCardWithdrawalViewSet

app_name = "giftcard"

urlpatterns = [
    path(
        "giftcard/check",
        GiftCardViewSet.as_view({"post": "check"}),
        name="giftcard-check",
    ),
    path(
        "giftcard/purchase",
        GiftCardViewSet.as_view({"post": "purchase"}),
        name="giftcard-purchase",
    ),
    path(
        "giftcard/mine/all",
        GiftCardViewSet.as_view({"get": "mine_all"}),
        name="giftcard-mine-all",
    ),
    path(
        "giftcard/mine",
        GiftCardViewSet.as_view({"get": "mine"}),
        name="giftcard-mine",
    ),
    path(
        "giftcard/purchase-status",
        GiftCardViewSet.as_view({"get": "purchase_status"}),
        name="giftcard-purchase-status",
    ),
    path(
        "giftcard/withdrawal/lookup",
        GiftCardWithdrawalViewSet.as_view({"post": "lookup"}),
        name="giftcard-withdrawal-lookup",
    ),
    path(
        "giftcard/withdrawal",
        GiftCardWithdrawalViewSet.as_view({"post": "create"}),
        name="giftcard-withdrawal",
    ),
]
