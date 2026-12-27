"""Capacity for new products, checked under the destination cart's lock."""

from django.conf import settings
from django.utils.translation import gettext as _
from rest_framework import status
from rest_framework.exceptions import APIException

from cart.models import Cart, CartItem


class CartLineLimit(APIException):
    """Refuses a new product to a shopper whose cart is full
    (``CartLineLimitErrorSerializer`` is its body)."""

    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "cart_line_limit"

    def __init__(self) -> None:
        limit = settings.CART_MAX_LINES
        super().__init__(
            _("Your cart can hold up to %(limit)s different products.")
            % {"limit": limit}
        )
        # DRF converts every input leaf to text. Keep the limit numeric.
        self.detail = {"detail": self.detail, "limit": limit}


def remaining_lines(line_count: int) -> int:
    """An older, larger cart keeps every line it already has."""
    return max(0, settings.CART_MAX_LINES - line_count)


def has_room(cart: Cart) -> bool:
    """Whether *cart* takes one more product."""
    return remaining_lines(CartItem.objects.filter(cart=cart).count()) > 0


def require_new_line(cart: Cart) -> None:
    if not has_room(cart):
        raise CartLineLimit
