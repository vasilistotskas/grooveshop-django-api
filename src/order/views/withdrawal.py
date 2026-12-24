"""The withdrawal function's API (``order.withdrawals.service``).

A guest's order opens by its number and the email it was placed with: the
public pair ``lookup`` then ``create``, which answers every number and email
that open nothing the same 404. An order placed from an account never opens
that way: its signed-in owner reads what is open (``eligibility_for_order``),
sends a statement and reads theirs by the order id.
"""

from __future__ import annotations

from django.db.models import Prefetch
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_view
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    create_schema_view_config,
)
from core.api.serializers import ErrorResponseSerializer
from core.api.views import BaseModelViewSet
from order.models import OrderWithdrawal, OrderWithdrawalItem
from order.serializers.withdrawal import (
    OrderWithdrawalCreateSerializer,
    OrderWithdrawalEligibilitySerializer,
    OrderWithdrawalLookupSerializer,
    OrderWithdrawalSerializer,
)
from order.throttles import OrderLookupThrottle
from order.withdrawals.service import (
    WithdrawalLinesError,
    WithdrawalNotAvailable,
    WithdrawalService,
)

serializers_config: SerializersConfig = {
    "lookup": ActionConfig(
        request=OrderWithdrawalLookupSerializer,
        response=OrderWithdrawalEligibilitySerializer,
        responses={404: ErrorResponseSerializer},
        operation_id="lookupOrderWithdrawal",
        summary=_("List what an order can be withdrawn from"),
        description=_(
            "The items of a guest's order that are still open to a "
            "withdrawal and the last day to send one, opened by the order "
            "number and the email it was placed with. An order placed from "
            "an account never opens here. Every number and email that open "
            "nothing answer the same 404."
        ),
        tags=["Orders"],
    ),
    "create": ActionConfig(
        request=OrderWithdrawalCreateSerializer,
        responses={
            201: OrderWithdrawalSerializer,
            404: ErrorResponseSerializer,
        },
        operation_id="createOrderWithdrawal",
        summary=_("Withdraw from an order"),
        description=_(
            "Send a withdrawal statement: for a guest's order by the order "
            "number and email, for an account's order as its signed-in owner "
            "by the order number alone. The "
            "statement is final: an acknowledgement is emailed with its "
            "content and time."
        ),
        tags=["Orders"],
    ),
    "eligibility_for_order": ActionConfig(
        response=OrderWithdrawalEligibilitySerializer,
        responses={404: ErrorResponseSerializer},
        operation_id="retrieveOrderWithdrawalEligibility",
        summary=_("What the owner can still withdraw from an order"),
        description=_(
            "The items of the signed-in owner's order that are still open to "
            "a withdrawal and the last day to send one. 404 when nothing is "
            "open."
        ),
        tags=["Orders"],
    ),
    "list_for_order": ActionConfig(
        response=OrderWithdrawalSerializer,
        many=True,
        paginated=False,
        responses={404: ErrorResponseSerializer},
        operation_id="listOrderWithdrawals",
        summary=_("List an order's withdrawal statements"),
        description=_("The statements the signed-in owner sent for an order."),
        tags=["Orders"],
    ),
}


def _not_available() -> NotFound:
    return NotFound(
        _("No order with these details can be withdrawn from."),
        code="withdrawal_not_available",
    )


def _statements():
    return OrderWithdrawal.objects.prefetch_related(
        Prefetch(
            "items",
            queryset=OrderWithdrawalItem.objects.select_related("order_item"),
        )
    )


@extend_schema_view(
    **create_schema_view_config(
        model_class=OrderWithdrawal,
        display_config={"tag": "Orders"},
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
        include_language_param=False,
        include_pagination_params=False,
    ),
)
class OrderWithdrawalViewSet(BaseModelViewSet):
    staff_actions = frozenset({"eligibility_for_order", "list_for_order"})
    queryset = OrderWithdrawal.objects.all()
    serializers_config = serializers_config
    # An order has a handful of statements at most: a plain array.
    pagination_class = None
    filter_backends = []

    def get_permissions(self):
        if self.action in {"eligibility_for_order", "list_for_order"}:
            self.permission_classes = [IsAuthenticated]
        else:
            # Open to anyone: the action checks the order number and email,
            # or the signed-in owner, itself.
            self.permission_classes = [AllowAny]
        return super().get_permissions()

    def get_throttles(self):
        if self.action in {"lookup", "create"}:
            # A number and an email that open an order say that this person
            # ordered here: the order lookup's own budget.
            return [OrderLookupThrottle(), *super().get_throttles()]
        return super().get_throttles()

    @action(detail=False, methods=["POST"])
    def lookup(self, request, *args, **kwargs):
        serializer = self.get_request_serializer()(data=request.data)
        serializer.is_valid(raise_exception=True)
        order = WithdrawalService.find_by_email(
            serializer.validated_data["order_id"],
            serializer.validated_data["email"],
        )
        eligibility = (
            WithdrawalService.eligibility(order) if order is not None else None
        )
        if eligibility is None:
            raise _not_available()
        return Response(self.get_response_serializer()(eligibility).data)

    def create(self, request, *args, **kwargs):
        user = request.user if request.user.is_authenticated else None
        serializer = self.get_request_serializer()(
            data=request.data, context={"is_authenticated": user is not None}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        # The history names a sender only where signing in is what opened
        # the order: a number and email may be anyone's, and a staff
        # identity's id belongs to another table.
        actor = None
        if "email" in data:
            order = WithdrawalService.find_by_email(
                data["order_id"], data["email"]
            )
        else:
            order = WithdrawalService.find_owned(data["order_id"], user)
            actor = user
        if order is None:
            raise _not_available()
        try:
            withdrawal = WithdrawalService.submit(
                order,
                key=data["key"],
                full_name=data["full_name"],
                lines=[
                    (line["item"], line["quantity"]) for line in data["lines"]
                ],
                reason=data["reason"],
                user=actor,
            )
        except WithdrawalNotAvailable as error:
            raise _not_available() from error
        except WithdrawalLinesError as error:
            raise ValidationError(
                {"lines": [error.message]}, code=error.code
            ) from error
        return Response(
            OrderWithdrawalSerializer(_statements().get(pk=withdrawal.pk)).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["GET"])
    def eligibility_for_order(self, request, pk: int, *args, **kwargs):
        order = WithdrawalService.find_owned(pk, request.user)
        eligibility = (
            WithdrawalService.eligibility(order) if order is not None else None
        )
        if eligibility is None:
            raise _not_available()
        return Response(self.get_response_serializer()(eligibility).data)

    @action(detail=True, methods=["GET"])
    def list_for_order(self, request, pk: int, *args, **kwargs):
        order = WithdrawalService.find_owned(pk, request.user)
        if order is None:
            raise _not_available()
        return Response(
            self.get_response_serializer()(
                _statements().filter(order=order), many=True
            ).data
        )
