from __future__ import annotations

import logging
import uuid
from datetime import datetime

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest
from django.utils import timezone
from django.utils.translation import gettext as _
from rest_framework.exceptions import NotFound
from rest_framework.request import Request

from b2b.services import B2BPricingService
from cart.agent_token import CartTokenNotPermitted, resolve_cart_token
from cart.limits import remaining_lines
from cart.models import Cart, CartAttribution, CartItem
from core.cart_id import cart_token_from_request, cart_uuid_from_request
from order.checkout.attribution import ClassifiedAttribution
from order.enum.attribution import OrderSourceType
from order.inventory.reservations import StockReservations
from order.models.order import CART_LINES_TAKEN_KEY, Order
from order.payments.cart_clear import (
    UNITS_BROUGHT_KEY,
    ordered_cart_quantities,
)
from order.payments.unpaid_orders import ReplaceableOrders
from product.models.product import Product
from promotion.coupons import CouponService
from promotion.engine.benefits import gift_pairs
from promotion.engine.evaluation import PromotionEngine
from tenant.membership import owns_rows_here

logger = logging.getLogger(__name__)


class CartServiceInitException(Exception):
    pass


def cart_item_pairs(
    request: Request | HttpRequest,
) -> list[tuple[Product, int]] | None:
    """``(product, quantity)`` for the cart the request addresses.

    Plus the free gifts the cart is entitled to (``gift_pairs``).
    ``None`` when it addresses none (no header, an unknown cart, a guest
    without one); an empty list for a cart with no lines. The shipping
    endpoints that ask whether the cart fits a carrier's parcels read it
    through here, so they find the cart exactly as the cart endpoints do.
    They are reads that reveal only fit, like ``GET /cart``, so a
    ``X-Cart-Token`` is accepted (the signed-in shopper's chat): it wins
    over ``X-Cart-Id`` and an invalid one is a 401, never a guest cart.
    """

    service = CartService(request, accepts_cart_token=True)
    cart = service.cart
    if cart is None:
        return None
    # The gifts the cart is entitled to ride in the parcel too; the
    # preview evaluation is the one the cart read runs.
    promo_result = PromotionEngine.evaluate(cart, user=service.owner)
    return [
        (item.product, item.quantity) for item in cart.get_items()
    ] + gift_pairs(promo_result)


def replaceable_orders(request: Request | HttpRequest) -> ReplaceableOrders:
    """The unpaid orders the next checkout of the cart the request
    addresses would replace; none when it addresses none.

    What a balance is shown without, as the quote prices without it: a
    shopper back from the payment page can spend again what their own
    unpaid order holds. The cart is found as :func:`cart_item_pairs` finds
    it, so never one that is not the caller's.
    """
    return ReplaceableOrders(CartService(request, accepts_cart_token=True).cart)


class CartAttributionService:
    """The one place a cart's first-touch source is decided.

    Every path that can take a cart from no lines to some goes through
    ``capture``, called BEFORE it writes the line: a new cart's first
    add, a refill after the shopper emptied it, a whole new list, a
    reorder, and the guest-to-account merge.
    """

    @classmethod
    def capture(
        cls,
        cart: Cart,
        touch: ClassifiedAttribution,
        *,
        touched_at: datetime | None = None,
    ) -> CartAttribution | None:
        """Record *touch* as the first touch of *cart*, or keep the one
        it has.

        ``touched_at`` is when *touch* was first recorded, given only
        when it is an earlier recording being carried over (the merge
        hands over the guest cart's). Without it the touch is happening
        now.

        - An empty cart takes *touch*, replacing whatever an earlier
          fill left: a cart refilled after being cleared starts over.
        - A cart that holds lines keeps its source. A touch happening
          now never replaces it, so the second add is a no-op.
        - A carried-over touch still wins over a later one, so a merge
          keeps the earliest source, and over no source at all.
        """
        current = CartAttribution.objects.filter(pk=cart.pk).first()
        holds_lines = CartItem.objects.filter(cart_id=cart.pk).exists()
        if holds_lines and (
            touched_at is None
            or (current is not None and current.created_at <= touched_at)
        ):
            return current
        at = touched_at or timezone.now()
        attribution, created = CartAttribution.objects.update_or_create(
            cart=cart,
            defaults={
                "source_type": touch.source_type,
                "source": touch.source,
                "medium": touch.medium,
                "campaign": touch.campaign,
                "referrer_host": touch.referrer_host,
                "landing_path": touch.landing_path,
                # An insert stamps ``created_at`` itself; only a
                # replacement honours this one.
                "created_at": at,
            },
        )
        if created and touched_at is not None:
            CartAttribution.objects.filter(pk=cart.pk).update(created_at=at)
            attribution.created_at = at
        return attribution


class CartService:
    """Resolves the cart a request addresses.

    ``accepts_cart_token`` says whether the caller's endpoint may be
    driven by an ``X-Cart-Token`` (see ``cart.agent_token``). A token
    wins over ``X-Cart-Id``, which is then ignored. A token is refused,
    never replaced by another cart: an invalid one raises
    ``CartTokenInvalid``, and one sent where it is not accepted raises
    ``CartTokenNotPermitted``.
    """

    def __init__(
        self,
        request: Request | HttpRequest,
        *,
        accepts_cart_token: bool = False,
    ):
        if not request:
            raise CartServiceInitException(
                "Request must be provided to initialize CartService."
            )

        self.request = request
        self.accepts_cart_token = accepts_cart_token
        self.cart: Cart | None = None
        self.cart_items: list[CartItem] = []
        #: What :meth:`merge_carts` said of the guest cart X-Cart-Id named.
        self.header_cart_added = False

        self._extract_cart_info()

        self._initialize_cart()

    def _extract_cart_info(self):
        self.cart_id: uuid.UUID | None = cart_uuid_from_request(self.request)
        self.token_cart: Cart | None = None
        token = cart_token_from_request(self.request)
        if token:
            if not self.accepts_cart_token:
                raise CartTokenNotPermitted
            self.token_cart = resolve_cart_token(token)

    def __str__(self):
        return f"Cart {self.cart.user if self.cart and self.cart.user else 'Anonymous'}"

    def __len__(self):
        return self.cart.total_items if self.cart else 0

    def __iter__(self):
        if self.cart:
            yield from self.cart_items

    @property
    def _user(self):
        """The caller as a cart's owner: a platform identity owns none."""
        user = self.request.user
        return user if owns_rows_here(user) else AnonymousUser()

    @property
    def owner(self):
        """Whom the cart belongs to as far as this request is concerned.

        The signed-in user, or the owner of the cart a cart token
        names: that request is anonymous yet acts on a signed-in
        cart, whose pricing (a wholesale buyer's) and coupons must
        follow the owner, never ``request.user``. ``None`` for guests.
        """
        if self.token_cart is not None:
            return self.token_cart.user
        user = self._user
        return user if user.is_authenticated else None

    def _initialize_cart(self):
        if self.token_cart is not None:
            self.cart = self.get_existing_cart()
        elif self._user.is_authenticated and self.cart_id:
            guest_cart = (
                Cart.objects.guest_carts().filter(uuid=self.cart_id).first()
            )
            if guest_cart:
                self.cart = self.get_or_create_cart()
            else:
                self.cart = self.get_existing_cart()
        else:
            self.cart = self.get_existing_cart()

        self.cart_items = self.cart.get_items() if self.cart else []
        if self.cart:
            self.cart.refresh_last_activity()

    def _bind_pricing(self, cart):
        """Attach the wholesale-pricing context to a cart this service
        hands out.

        Both materialization methods below route through here, so EVERY
        instance a view receives — retrieve/update/destroy, coupon
        apply/remove, the quote — carries the same bound prices, and the
        preview totals always match the amount the order is created
        at. (The views' own ``for_detail`` reloads transplant the context
        off these instances rather than re-resolving.) No-op for guests,
        non-approved users and disabled tenants.
        """
        if cart is not None:
            B2BPricingService.bind_cart(cart, self.owner)
        return cart

    def get_existing_cart(self):
        if self.token_cart is not None:
            return self._bind_pricing(self.token_cart)

        user = self._user

        if user.is_authenticated:
            cart = Cart.objects.filter(user=user).first()
            if cart:
                self._merge_header_cart(cart)
            return self._bind_pricing(cart)
        else:
            if self.cart_id:
                return self._bind_pricing(
                    Cart.objects.guest_carts().filter(uuid=self.cart_id).first()
                )

            return None

    def get_or_create_cart(self):
        if self.token_cart is not None:
            return self._bind_pricing(self.token_cart)

        user = self._user

        if user.is_authenticated:
            cart, _created = Cart.objects.get_or_create(user=user)
            self._merge_header_cart(cart)
            return self._bind_pricing(cart)
        else:
            if self.cart_id:
                cart = (
                    Cart.objects.guest_carts().filter(uuid=self.cart_id).first()
                )
                if cart:
                    return self._bind_pricing(cart)

            return Cart.objects.create(user=None)

    def _merge_header_cart(self, cart: Cart) -> None:
        """Merge the guest cart X-Cart-Id names into the account's *cart*."""
        if not self.cart_id:
            return
        guest_cart = (
            Cart.objects.guest_carts().filter(uuid=self.cart_id).first()
        )
        if guest_cart:
            self.header_cart_added = self.merge_carts(guest_cart, cart)

    @staticmethod
    def _join_awaiting_orders(
        *, source_cart: Cart, target_cart: Cart, held: dict[int, dict[int, int]]
    ) -> int:
        """Make the orders awaiting an online payment on either cart ready
        for one cart to hold both carts' lines, before any line moves.
        Returns how many moved from *source_cart* to *target_cart*.

        A settlement finds an order's lines in its cart by product, and in
        the joined cart the same product may be the other cart's. So an
        order whose own cart no longer holds all it ordered (the shopper
        took a line out after ordering) records the units it still holds
        (``UNITS_BROUGHT_KEY``), and its settlement takes no more. The
        caller holds both carts' locks; the orders are locked in one
        statement, in pk order.
        """
        source_name = str(source_cart.uuid)
        named = Q(
            metadata__contains={"cart_snapshot": {"cart_uuid": source_name}}
        ) | CartService._awaiting_on(target_cart)
        moved = 0
        for order in (
            Order.objects.awaiting_online_payment()
            .filter(named)
            .order_by("pk")
            .select_for_update(of=("self",))
        ):
            snapshot = order.metadata.get("cart_snapshot", {})
            moves = snapshot.get("cart_uuid") == source_name
            lines = held[source_cart.pk if moves else target_cart.pk]
            ordered = ordered_cart_quantities(order)
            brought = {
                product_id: min(units, lines[product_id])
                for product_id, units in ordered.items()
                if product_id in lines
            }
            if moves:
                snapshot["cart_uuid"] = str(target_cart.uuid)
                moved += 1
            if brought != ordered:
                snapshot[UNITS_BROUGHT_KEY] = {
                    str(product_id): units
                    for product_id, units in brought.items()
                }
            if moves or brought != ordered:
                order.metadata["cart_snapshot"] = snapshot
                order.save(update_fields=["metadata"])
        return moved

    @staticmethod
    def _awaiting_on(cart: Cart) -> Q:
        named = Q(
            metadata__contains={"cart_snapshot": {"cart_uuid": str(cart.uuid)}}
        )
        if cart.user_id is not None:
            named |= Q(user_id=cart.user_id)
        return named

    @staticmethod
    def orders_awaiting_on(cart: Cart) -> list[Order]:
        """The orders awaiting an online payment whose lines are in *cart*:
        its owner's (settlement finds a signed-in order's cart by its user)
        and the guest orders an earlier sign-in moved to it."""
        return list(
            Order.objects.awaiting_online_payment()
            .filter(CartService._awaiting_on(cart))
            .exclude(metadata__has_key=CART_LINES_TAKEN_KEY)
        )

    @transaction.atomic
    def claim(self, cart_uuid: uuid.UUID) -> tuple[Cart, bool] | None:
        """Bring the guest cart a link names to the shopper, and return the
        cart they go on with and whether this request added products to some
        it already held.

        The shopper's own cart, the one the request addresses, is kept
        whenever it holds lines: the link's is merged into it
        (:meth:`merge_carts`) and is gone, its reminders with it. A guest
        with no lines goes on with the link's cart itself. An account always
        keeps its own.

        A link that names no guest cart any more adds nothing: its lines may
        be in the shopper's cart since an earlier claim or sign-in, so that
        cart is the answer while it holds any, else ``None``. When the
        account's request named the link's cart in X-Cart-Id too, this
        service merged it as it was made.
        """
        claimed = Cart.objects.guest_carts().filter(uuid=cart_uuid).first()
        if claimed is None:
            return self._own_cart_with_lines(
                added=self.header_cart_added and cart_uuid == self.cart_id
            )
        own = self.cart
        if own is None and self._user.is_authenticated:
            own = self.get_or_create_cart()

        # Both rows, in the order every merge takes them. One that went
        # meanwhile (ordered, or merged by the same click sent twice) is
        # not merged into.
        there = Cart.lock_rows(*[cart.pk for cart in (claimed, own) if cart])
        if claimed.pk not in there:
            return self._own_cart_with_lines()
        if own is not None and own.pk not in there:
            # An account whose cart was ordered meanwhile starts its next
            # one with the link's products. That cart is newer than the
            # link's, so its row is still the second one locked.
            own = self.get_or_create_cart() if own.user_id is not None else None

        if own is None or own.pk == claimed.pk:
            return self._go_on_with(claimed), False
        if own.user_id is not None or own.items.exists():
            added = self.merge_carts(claimed, own)
            return self._go_on_with(own), added
        self.merge_carts(own, claimed)
        return self._go_on_with(claimed), False

    def lock_cart(self) -> Cart | None:
        """Lock the row of the cart this request writes to, before any of its
        lines (``Cart.lock_row``), and return the cart. ``None`` when it is
        gone and the request names no other.

        The request resolved its cart without a lock, so a sign-in can have
        merged and deleted it since, or an order taken it. A request that
        names the account goes on with the cart the account has now. A guest
        cart's lines are in a cart the request does not name: the caller
        refuses, and writes nothing.
        """
        if self.cart is None or self.cart.lock_row():
            return self.cart
        if self.owner is None:
            return None
        cart = self.get_or_create_cart()
        return self._go_on_with(cart) if cart.lock_row() else None

    def _own_cart_with_lines(
        self, *, added: bool = False
    ) -> tuple[Cart, bool] | None:
        """The shopper's own cart while it holds lines. Read anew: another
        request of theirs may have made it since this one began."""
        cart = self.get_existing_cart()
        if cart is None or not cart.items.exists():
            return None
        return self._go_on_with(cart), added

    def _go_on_with(self, cart: Cart) -> Cart:
        self.cart = self._bind_pricing(cart)
        self.cart_items = cart.get_items()
        cart.refresh_last_activity()
        return cart

    @transaction.atomic
    def merge_carts(
        self, source_cart: Cart, target_cart: Cart | None = None
    ) -> bool:
        """Merge *source_cart* into *target_cart* and delete it. Returns
        whether that added units to a target that held lines already: a
        product of its own, or more of one, within the stock."""
        if not target_cart:
            target_cart = self.cart

        if not target_cart or not source_cart:
            return False

        if target_cart.id == source_cart.id:
            return False

        # Lock both cart rows, in pk order, before anything moves. Checkout
        # and ``StockReservations.reserve_cart_stock`` take the cart row first
        # too, so the rehoming of the holds below runs one at a time with
        # them, and cart rows are always taken lowest pk first.
        untold = dict(
            Cart.objects.select_for_update()
            .filter(pk__in=[source_cart.pk, target_cart.pk])
            .order_by("pk")
            .values_list("pk", "products_left_out")
        )
        # Decide what each cart brings before repointing unpaid orders.
        # A later settlement must never take a product that did not fit.
        held = {
            cart.pk: dict(
                CartItem.objects.filter(cart_id=cart.pk)
                .order_by("pk")
                .values_list("product_id", "quantity")
            )
            for cart in (source_cart, target_cart)
        }
        target = held[target_cart.pk]
        source = held[source_cart.pk]
        room = remaining_lines(len(target))
        new_products = [pk for pk in source if pk not in target]
        omitted = set(new_products[room:])
        for product_id in omitted:
            del source[product_id]
        if omitted or untold.get(source_cart.pk):
            # Kept on the cart, not said by this request: the first one after
            # a sign-in is often the checkout's quote or the delivery's price,
            # which answer with no cart (``take_merge_warning``).
            Cart.objects.filter(pk=target_cart.pk).update(
                products_left_out=True
            )

        # Before any line moves: whether the target already holds lines
        # is what decides which source the merged cart keeps. A guest
        # cart that was emptied brings no lines, so its source brings
        # nothing either.
        source_touch = CartAttribution.objects.filter(pk=source_cart.pk).first()
        if source_touch is not None and source:
            CartAttributionService.capture(
                target_cart,
                ClassifiedAttribution(
                    source_type=OrderSourceType(source_touch.source_type),
                    source=source_touch.source,
                    medium=source_touch.medium,
                    campaign=source_touch.campaign,
                    referrer_host=source_touch.referrer_host,
                    landing_path=source_touch.landing_path,
                ),
                touched_at=source_touch.created_at,
            )

        # The guest's orders still awaiting an online payment name the cart
        # they were built from, and settlement clears their lines from it
        # (#839) while a repeat checkout looks them up by it (#806). That
        # cart is deleted below, so they move to the merged cart: otherwise
        # a payment settling after the sign-in leaves its paid lines in the
        # shopper's cart for a second order. Locked after both carts and
        # before any cart line, the order settlement and checkout lock in.
        repointed = self._join_awaiting_orders(
            source_cart=source_cart, target_cart=target_cart, held=held
        )
        # Their units are out of ``stock`` already (checkout took them), as
        # are those of the target cart's own orders awaiting a payment, so
        # the stock cap below counts both as this cart's: otherwise a merged
        # line capped at the stock left would lose the shopper's own units
        # when a settlement takes an order's out of it. The orders just
        # moved name the target by now, so they are among its own.
        reserved: dict[int, int] = {}
        for order in self.orders_awaiting_on(target_cart):
            for product_id, quantity in ordered_cart_quantities(order).items():
                reserved[product_id] = reserved.get(product_id, 0) + quantity

        lines_moved = 0
        lines_combined = 0
        lines_raised = 0
        lines_capped = 0

        # ``of=("self",)``: the merge reads each product (stock cap) but
        # never writes one. Without it the join locked every product row
        # of the guest cart in its line order, which a checkout locking
        # the same products in pk order deadlocks with.
        for item in (
            source_cart.items.select_for_update(of=("self",))
            .exclude(product_id__in=omitted)
            .select_related("product")
        ):
            existing_item = (
                CartItem.objects.select_for_update()
                .filter(cart=target_cart, product=item.product)
                .first()
            )

            if existing_item:
                # Cap the merged quantity at available stock so a
                # guest→user merge can't silently stack a line past stock
                # (the login-time analog of the add-to-cart cumulative
                # check). Best-effort UX gate only — the authoritative
                # oversell guard remains StockReservations.reserve_stock at
                # checkout. Only caps when stock is positive, so an
                # out-of-stock product's line isn't zeroed mid-merge.
                merged_quantity = existing_item.quantity + item.quantity
                stock = item.product.stock if item.product else 0
                available = stock + reserved.get(item.product_id, 0)
                if stock > 0 and merged_quantity > available:
                    merged_quantity = available
                    lines_capped += 1
                lines_raised += merged_quantity > existing_item.quantity
                existing_item.quantity = merged_quantity
                existing_item.save()
                item.delete()
                lines_combined += 1
            else:
                item.cart = target_cart
                item.save()
                lines_moved += 1

        # Once the lines have moved: a code is judged on what it applies to.
        CouponService.merge(source_cart, target_cart)

        if self.cart is not None and target_cart == self.cart:
            self.cart_items = self.cart.get_items()

        source_uuid = source_cart.uuid
        # Stock holds are keyed by the CART UUID (`session_id`), and the
        # source cart is about to stop existing. Left behind, the guest's
        # own holds become unreachable AND keep counting against
        # availability: `decrement_stock(respect_reservations=True)`
        # subtracts every active reservation, so the shopper who placed
        # them is the one blocked from checking out — with the last units
        # of a scarce product, by exactly their own quantity. They cannot
        # even be released, since `release_reservations` matches on
        # `reserved_by` (null for a guest) or the CURRENT cart's uuid.
        # So they move with the cart, and gain the owner they now have. Last:
        # this locks their products, which checkout locks after the lines.
        rehomed = StockReservations.rehome_cart_holds(
            source_cart, target_cart, omitted=omitted
        )
        source_cart.delete()
        # One line per merge answers "why did my cart change after
        # logging in" without DB archaeology — especially which lines
        # were quantity-capped at stock.
        logger.info(
            "Merged guest cart %s into cart %s: moved=%s combined=%s "
            "capped_at_stock=%s omitted=%s rehomed_reservations=%s "
            "repointed_orders=%s",
            source_uuid,
            target_cart.id,
            lines_moved,
            lines_combined,
            lines_capped,
            len(omitted),
            rehomed,
            repointed,
        )
        return bool(target) and bool(lines_moved or lines_raised)

    def take_merge_warning(self, cart: Cart) -> str | None:
        """What to tell the shopper whose *cart* did not take all of another
        one (``merge_carts``), said once: by the first answer that shows them
        the cart, whichever request joined the two.

        *cart* is the row as this answer read it. A staff member's list of
        carts tells nobody, and neither does the shopping assistant's read
        with a cart token: the shopper would not see it.
        """
        if (
            not cart.products_left_out
            or self.token_cart is not None
            or self.cart is None
            or self.cart.pk != cart.pk
        ):
            return None
        # Of two answers at once, one says it.
        if not Cart.objects.filter(pk=cart.pk, products_left_out=True).update(
            products_left_out=False
        ):
            return None
        return _(
            "Some products were left out because your cart can hold "
            "up to %(limit)s different products."
        ) % {"limit": settings.CART_MAX_LINES}

    @staticmethod
    def load_for_detail(cart: Cart) -> Cart:
        """Re-load *cart* through ``for_detail()`` for serialization.

        The items are prefetched, and every total is of them, where the bare
        row this service hands out would re-run ``get_items()`` per
        ``total_*`` property and N+1 per line (G0081). The wholesale
        pricing context is transplanted onto the fresh instance of the
        SAME row, or it would silently fall back to retail prices, the
        preview != charge desync the binding design prevents. Same
        request, same user, same row: the context is reused as-is.

        A caller that no longer holds the cart's lock can find it gone, merged
        or bought meanwhile: answered 404, as a write to such a cart is, though
        what the caller wrote before it let the lock go stays written.
        """
        try:
            reloaded = Cart.objects.for_detail().get(pk=cart.pk)
        except Cart.DoesNotExist:
            raise NotFound(_("Cart not found"), code="cart_not_found") from None
        context = getattr(cart, "_b2b_pricing", None)
        if context is not None:
            reloaded._b2b_pricing = context
            # The items prefetch routes through CartItem.objects
            # .for_list(), whose select_related("cart") hands every
            # line its OWN (unbound) cart instance: re-point them at the
            # bound cart or the serializer prices lines at retail while
            # the cart totals say wholesale.
            prefetched = getattr(reloaded, "_prefetched_objects_cache", {})
            for item in prefetched.get("items", []):
                item.cart = reloaded
        return reloaded

    def get_cart_by_id(self, cart_uuid: str | uuid.UUID):
        """Return the cart identified by ``cart_uuid`` if the caller owns it.

        Authenticated users may only fetch their own cart. Anonymous
        callers may only fetch the guest cart bound to the X-Cart-Id
        header captured during ``_extract_cart_info``. The lookup uses
        the public UUID
        rather than the integer PK so the namespace is not enumerable.
        """
        try:
            normalized = (
                cart_uuid
                if isinstance(cart_uuid, uuid.UUID)
                else uuid.UUID(str(cart_uuid))
            )
        except ValueError, TypeError:
            return None

        if self.token_cart is not None:
            return (
                Cart.objects.for_detail()
                .filter(uuid=normalized, pk=self.token_cart.pk)
                .first()
            )
        if self._user.is_authenticated:
            return (
                Cart.objects.for_detail()
                .filter(uuid=normalized, user=self._user)
                .first()
            )
        if self.cart_id == normalized:
            return (
                Cart.objects.for_detail()
                .filter(uuid=normalized, user__isnull=True)
                .first()
            )
        return None

    def get_cart_item(self, product_id: int | None):
        if self.cart:
            return self.cart.items.filter(product_id=product_id).first()
        return None
