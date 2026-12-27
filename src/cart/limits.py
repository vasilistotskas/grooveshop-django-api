"""How much a cart holds: how many different products, checked under the
destination cart's lock, and how many units a line may ask for."""

from django.conf import settings
from django.utils.translation import gettext as _
from rest_framework import status
from rest_framework.exceptions import APIException, ErrorDetail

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


def require_list(line_count: int) -> None:
    """Refuse a whole new list longer than a cart may be. The list is the
    cart it makes, so nothing else is to be counted."""
    if line_count > settings.CART_MAX_LINES:
        raise CartLineLimit


def quantity_refusal(quantity: int, *, held: int = 0) -> ErrorDetail | None:
    """Why a line that has *held* units may not ask for *quantity*, whatever
    the stock. It can have more than one write may ask for (two adds, a
    merge), and to keep or lower them asks for none."""
    if quantity <= 0:
        return ErrorDetail(
            _("Quantity must be greater than zero."),
            code="quantity_not_positive",
        )
    if quantity > max(held, settings.CART_MAX_LINE_QUANTITY):
        return ErrorDetail(
            _("Quantity cannot exceed %(limit)s.")
            % {"limit": settings.CART_MAX_LINE_QUANTITY},
            code="quantity_too_large",
        )
    return None
