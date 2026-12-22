"""Whether a cart and a shipping address may be checked out."""

import logging
from typing import Any, NoReturn

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from order.checkout.order_fields import CheckoutOrderFields
from order.checkout.quote import (
    OrderQuoteService,
)
from order.exceptions import (
    OrderTotalChangedError,
)
from order.inventory.reservations import StockReservations
from order.payments.unpaid_orders import ReplaceableOrders
from shipping.enum import ShippingKind
from shipping.exceptions import (
    ShippingProviderNotFoundError,
    ShippingRegionUnavailableError,
    ShippingUnavailableError,
)
from shipping.rates import ShippingRates
from shipping.services import ShippingService

logger = logging.getLogger(__name__)


class CheckoutValidation:
    @classmethod
    def _refuse_unpriced(
        cls,
        cart,
        *,
        user,
        pay_way,
        shipping_address: dict[str, Any],
        loyalty_points_to_redeem: int | None,
        gift_card_codes: list[str] | None,
    ) -> NoReturn:
        """Answer a creation whose locked quote could not price the
        delivery (``ShippingPriceUnresolvedError``): the parcel it weighed
        was not the one the live price was resolved for, so the cart
        changed in between, or the cached price expired.

        The transaction has rolled back and nothing is locked. The cart
        is priced again, which may ask the carrier, and the creation is
        refused as a changed total with that quote: the client shows it
        and orders again, now against a resolved price.
        """
        raise OrderTotalChangedError(
            OrderQuoteService.quote(
                cart,
                user=user,
                email=shipping_address.get("email") or "",
                pay_way=pay_way,
                shipping=CheckoutOrderFields._shipping_choice(shipping_address),
                loyalty_points=loyalty_points_to_redeem,
                gift_card_codes=gift_card_codes,
            )
        )

    @classmethod
    def validate_cart_for_checkout(cls, cart) -> dict[str, Any]:
        """
        Validate cart is ready for checkout.

        Performs comprehensive validation of cart state including:
        - Cart is not empty
        - All products still exist
        - All products are in stock

        Args:
            cart: Cart object to validate

        Returns:
            dict: Validation results with structure:
                {
                    'valid': bool,
                    'errors': list[str],
                    'warnings': list[str],
                    'insufficient_stock': bool,
                }

            ``insufficient_stock`` says whether any error is a stock
            shortfall — the stable fact a client branches on, where
            ``errors`` is text in the request's language.

        Example:
            >>> result = CheckoutValidation.validate_cart_for_checkout(cart)
            >>> if not result['valid']:
            ...     print(f"Validation failed: {result['errors']}")
            >>> if result['warnings']:
            ...     print(f"Warnings: {result['warnings']}")
        """
        errors = []
        warnings = []
        insufficient_stock = False

        # Get cart items with optimized prefetching
        cart_items = cart.get_items()

        # Check 1: Cart not empty
        if not cart_items.exists():
            errors.append(_("Cart is empty"))
            return {
                "valid": False,
                "errors": errors,
                "warnings": warnings,
                "insufficient_stock": insufficient_stock,
            }

        # What the order this checkout replaces gives back is the cart's.
        coming_back = ReplaceableOrders(cart).units

        # Check 2: All products exist, are active, and are in stock
        for cart_item in cart_items:
            product = cart_item.product

            # Check product exists
            if not product:
                errors.append(_("Product in cart no longer exists"))
                continue

            product_display_name = (
                product.safe_translation_getter("name", any_language=True) or ""
            )

            # Check product is active and not soft-deleted
            if not product.is_purchasable:
                errors.append(
                    _("Product '{product}' is no longer available").format(
                        product=product_display_name
                    )
                )
                continue

            # Check product is in stock (exclude this cart's own
            # reservations so they don't count against itself)
            available_stock = StockReservations.get_available_stock(
                product.id,
                exclude_session_id=str(cart.uuid),
            ) + coming_back.get(product.id, 0)
            if available_stock < cart_item.quantity:
                insufficient_stock = True
                errors.append(
                    _(
                        "Product '{product}' has insufficient stock. "
                        "Available: {available}, Requested: {requested}"
                    ).format(
                        product=product_display_name,
                        available=available_stock,
                        requested=cart_item.quantity,
                    )
                )

        # Return validation results
        return {
            "valid": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
            "insufficient_stock": insufficient_stock,
        }

    @classmethod
    def validate_shipping_address(
        cls,
        address: dict[str, Any],
        *,
        pay_way: Any | None = None,
    ) -> None:
        """
        Validate shipping address completeness.

        Validates that all required fields are present and properly formatted.
        Required fields:
        - first_name, last_name
        - email (valid format)
        - street, city, zipcode, and street_number for a home delivery
        - country_id
        - phone

        Args:
            address: Dictionary containing shipping address fields

        Raises:
            ValidationError: With field-specific errors if validation fails

        Example:
            >>> try:
            ...     CheckoutValidation.validate_shipping_address({
            ...         'first_name': 'John',
            ...         'last_name': 'Doe',
            ...         'email': 'john@example.com',
            ...         'street': 'Main St',
            ...         'street_number': '123',
            ...         'city': 'Athens',
            ...         'zipcode': '12345',
            ...         'country_id': 1,
            ...         'phone': '+30123456789'
            ...     })
            ... except ValidationError as e:
            ...     print(f"Validation failed: {e.message_dict}")
        """

        # Values are a mix: `_( ... )` lazy translations from this
        # method and plain `str` from the shipping provider's validator.
        # `StrOrPromise` is django-stubs-ext's public spelling for that.
        errors: dict[str, list[StrOrPromise]] = {}

        # Required fields
        required_fields = [
            "first_name",
            "last_name",
            "email",
            "street",
            "street_number",
            "city",
            "zipcode",
            "country_id",
            "phone",
        ]

        # A pickup point's catalogue address may hold its number in the
        # street line (``address_of_pickup_point``): only a home delivery
        # needs one of its own.
        if address.get("shipping_kind") == ShippingKind.PICKUP_POINT:
            required_fields.remove("street_number")

        # Check for missing required fields
        for field in required_fields:
            if not address.get(field):
                errors[field] = [_("This field is required")]

        # Carrier-specific validation runs through the registry below
        # (see ``ShippingService.validate_order_payload``) — each
        # provider adapter owns its own field-level rules so this
        # method stays carrier-agnostic.
        validation_payload = dict(address)

        provider_code = address.get("shipping_provider_code")
        kind_value = address.get("shipping_kind")
        if provider_code and kind_value:
            try:
                provider_errors = ShippingService.validate_order_payload(
                    provider_code=provider_code,
                    kind=kind_value,
                    payload=validation_payload,
                )
            except ShippingProviderNotFoundError:
                errors["shipping_provider_code"] = [
                    _("Unknown shipping provider.")
                ]
            else:
                for field, messages in provider_errors.items():
                    errors.setdefault(field, []).extend(messages)

        # Validate email format if provided
        email = address.get("email")
        if email:
            try:
                validate_email(email)
            except ValidationError:
                errors["email"] = [_("Enter a valid email address")]

        # Validate phone format (basic check - not empty and reasonable length)
        phone = address.get("phone")
        if phone and (len(phone) < 8 or len(phone) > 20):
            errors["phone"] = [_("Enter a valid phone number")]

        # Validate country_id is a positive integer or valid string
        country_id = address.get("country_id")
        if country_id is not None:
            # Country ID can be either an integer or a string (alpha_2 code)
            if isinstance(country_id, str):
                # String country codes are valid (e.g., 'US', 'GR')
                if len(country_id) < 2:
                    errors["country_id"] = [
                        _("Country ID must be a valid country code")
                    ]
            else:
                try:
                    country_id = int(country_id)
                    if country_id <= 0:
                        errors["country_id"] = [
                            _("Country ID must be a positive integer")
                        ]
                except ValueError, TypeError:
                    errors["country_id"] = [
                        _("Country ID must be a valid integer or country code")
                    ]

        # Availability gate: an active ShippingRate must exist for the
        # resolved (provider, kind, country). Checked here — without
        # the weight cap, which isn't known until the cart total is
        # computed later in order creation — so an unavailable
        # combination (the common Cyprus case: no rate added yet)
        # surfaces as a field-scoped 400 before any stock or payment
        # work happens, rather than only when ``shipping_cost`` is
        # reached deep inside order creation.
        if not errors.get("shipping_provider_code") and not errors.get(
            "country_id"
        ):
            # A pickup point is judged by its country; a home delivery by
            # the zone of its region too.
            region_id = (
                address.get("region_id")
                if kind_value == "home_delivery"
                else None
            )
            resolved_provider_code = provider_code
            if not resolved_provider_code and kind_value == "home_delivery":
                resolved_provider_code = (
                    ShippingRates.resolve_home_delivery_provider(
                        address.get("country_id"), region_id=region_id
                    )
                )
            if resolved_provider_code and kind_value:
                try:
                    ShippingRates.active_rate(
                        provider_code=resolved_provider_code,
                        kind=kind_value,
                        country_code=address.get("country_id"),
                        region_id=region_id,
                    )
                except ShippingRegionUnavailableError:
                    errors["shipping_provider_code"] = [
                        _(
                            "This shipping method does not deliver to "
                            "the selected region."
                        )
                    ]
                except ShippingUnavailableError:
                    errors["shipping_provider_code"] = [
                        _(
                            "This shipping method is not available for "
                            "the selected country."
                        )
                    ]

        # If there are errors, raise ValidationError
        if errors:
            raise ValidationError(errors)
