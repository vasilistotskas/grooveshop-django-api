"""An agent's checkout: the order it already placed, the unpaid cart that
refuses a second one, and the limit on unpaid online orders."""

import logging
from uuid import UUID

from cart.models import Cart
from core import store_settings
from order.checkout.attribution import (
    AttributionInput,
)
from order.exceptions import (
    CartHasUnpaidOrderError,
    UnpaidOrderLimitError,
)
from order.models.order import (
    Order,
)
from order.payments.unpaid_orders import ReplaceableOrders
from pay_way.enum.settlement import PaySettlement

logger = logging.getLogger(__name__)


class AgentCheckout:
    @staticmethod
    def order_for_agent_checkout(agent_checkout: UUID) -> Order | None:
        """The order this agent checkout placed, if it placed one.

        The agent gateway names its checkout on order creation, and a
        checkout places one order (``order_agent_checkout_unique``): a
        repeat of its creation, a retry after an answer that never
        arrived or a second call that raced the first, is answered with
        this order. Deleted orders count: the checkout placed it, and
        deleting it does not let the checkout place another.

        Read by ``OrderViewSet.create`` before anything else (the
        first order may have emptied or deleted the cart), and under the
        cart row lock by ``create_order_from_cart``, where two calls of
        one checkout serialise and the second finds the first's committed
        order.
        """
        return (
            Order.objects.all_with_deleted()
            .filter(agent_checkout=agent_checkout)
            .first()
        )

    @staticmethod
    def _enforce_unpaid_order_limit(
        *, cart: Cart, pay_way, user, email: str
    ) -> None:
        """Refuse a new online-payment order when the customer already has
        ``ORDER_MAX_UNPAID_ONLINE_ORDERS`` waiting for their payment.

        Such an order holds its stock until it is paid or auto-canceled
        (``auto_cancel_stuck_pending_orders``), so without a bound anyone
        can lock stock by starting checkouts they never pay. The customer
        is the account, or the email for a guest. The two are deliberately
        not counted together: an address typed at a checkout proves nothing
        about who typed it, so it must not count against the person who has
        it, nor say anything about them. Per store: the setting is a tenant
        ``Setting``. Offline methods are not counted (they are expected to
        sit PENDING until the carrier remits). ``0`` turns it off. The cart's own orders that the new one replaces are not
        counted (``order.checkout.supersede``). Counted under the cart lock, so two carts of one customer
        racing can overshoot by the number in flight, not without bound.
        """
        if PaySettlement(pay_way.settlement) != PaySettlement.ONLINE:
            return
        limit = int(
            store_settings.store_setting("ORDER_MAX_UNPAID_ONLINE_ORDERS")
        )
        if limit <= 0:
            return
        waiting = Order.objects.holding_stock_for_online_payment().exclude(
            pk__in=ReplaceableOrders(cart).ids
        )
        if user is not None and user.is_authenticated:
            waiting = waiting.filter(user=user)
        elif email:
            waiting = waiting.filter(
                user__isnull=True, email__same_mailbox=email
            )
        else:
            return
        if waiting.count() >= limit:
            raise UnpaidOrderLimitError(limit)

    @staticmethod
    def _refuse_agent_order_on_unpaid_cart(
        cart, attribution: AttributionInput | None
    ) -> None:
        """Refuse an agent gateway order from a cart whose earlier order
        still awaits its online payment.

        Such an order keeps its cart until the payment lands
        (``Order.awaits_online_payment``), so the same lines can be
        ordered again. A person does that on purpose ("Back, then order
        again"), and an order without a believed agent protocol is not
        looked at here. Through the gateway it is a platform that lost
        its checkout or sent it twice: a second order for the same goods
        the buyer never asked for, whatever its own pay way.

        The earlier order is any order of this cart that still awaits its
        online payment (``OrderQuerySet.awaiting_online_payment``), an
        agent's or not.

        Called by ``create_order_from_cart`` under the cart row lock, so
        two agent orders racing for one cart are judged one after the
        other and the second finds the first's committed order.
        """
        if attribution is None or not attribution.from_agent:
            return
        waiting_id = (
            Order.objects.awaiting_online_payment()
            .filter(
                metadata__contains={
                    "cart_snapshot": {"cart_uuid": str(cart.uuid)}
                }
            )
            .values_list("id", flat=True)
            .first()
        )
        if waiting_id is None:
            return
        logger.warning(
            "Refused an agent order on cart %s: order %s awaits its "
            "online payment",
            cart.uuid,
            waiting_id,
        )
        raise CartHasUnpaidOrderError
