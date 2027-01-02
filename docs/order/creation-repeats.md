# Order system: a cart ordered again

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

### 3.2 Repeats: the storefront's, and one agent checkout, one order
- **The storefront names no checkout.** A hosted-payment order (Viva, Stripe)
  keeps the cart, so the same cart can be submitted again: the same checkout
  resumes its order, a changed one replaces it (both below), so a shopper
  has at most one order they can still pay. The agent
  gateway names its checkout instead, and is answered by it (next).
- **One agent checkout, one order** (`Order.agent_checkout`, #637). The
  agent gateway sends its checkout session's id as `agentCheckout` and,
  when an order call goes unanswered, asks again with the same id. A
  repeat is answered with the order that checkout placed, the same `201`
  and body the first call got, and creates, refuses and sends nothing.
  - **Only the gateway names one.** `agentCheckout` is believed beside the
    gateway's secret in `X-Internal-Gateway` alone
    (`OrderViewSet._named_agent_checkout`), as `agentProtocol` is
    ([§3.4](creation-records.md)). From any other caller it is refused,
    a malformed value included, before anything is looked up or created
    (`OrderViewSet._refuse_agent_checkout`: 400 with `code`
    `agent_checkout_not_allowed` under `fields.agentCheckout`). Refused,
    not dropped: a gateway whose secret Django does not hold would
    otherwise have its checkout ignored, and every repeat of an order
    whose answer it lost would place another. The storefront never sends
    the field.
  - **First, before anything is judged, the body's validation included.**
    `OrderViewSet.create` reads the bare id from the body (through the
    request serializer's own `agent_checkout` field; a malformed value
    names no checkout and the validation refuses it) and looks the
    checkout up (`AgentCheckout.order_for_agent_checkout`) before the body
    is validated. The first order took the stock and kept (online), emptied
    or deleted (cash on delivery) the cart, and validation reads rows that
    can change after it (an active carrier, a country, a region), so the
    validation and the pay way, cart, stock and unpaid-cart checks could
    each refuse the repeat of an order that exists.
  - **No live stock hold is needed.** Creation reconciles the cart's holds
    under the product locks (`CheckoutStockConsumption._consume_stock_for_order`): a missing or
    expired hold is released and the cart's quantity is taken from the
    stock that other carts' active holds leave. A call whose first attempt
    never reached Django is an ordinary creation, refused only when that
    stock no longer covers the cart.
  - **Under the cart lock.** The locked half (`_create_order_locked`)
    looks it up again right after the cart row lock and before `_refuse_agent_order_on_unpaid_cart`.
    Two calls of one checkout on one cart serialise there and the second
    returns the first's committed order.
  - **The index.** `order_agent_checkout_unique` is a partial unique index
    over the non-NULL ids (orders not placed through the gateway carry
    NULL). Two calls on two different carts can both miss the lookup; the
    second insert is then rejected, read off the error by its constraint
    name and raised as `AgentCheckoutOrderedError`, so it rolls back
    whatever it took.
  - **A refusal after a racing commit.** When a call is refused after the
    first lookup (the body's validation or the pay way, which read rows
    that changed meanwhile, the cart the racing call deleted, its stock,
    the index), the view looks again and answers the order if the checkout
    has one now; otherwise the refusal stands.
  - The response carries `agentCheckout`
    (`OrderDetailSerializer`; null for any other order), and so does the
    gateway's internal read of an order.
- **An agent order is refused while its cart's earlier order awaits its
  online payment** (`AgentCheckout._refuse_agent_order_on_unpaid_cart`, #692).
  The repeat submit above is a person's own act on the storefront ("Back,
  then order again"). Through the agent gateway it is a
  platform that lost its checkout or sent it twice: a second order for the
  same goods, with its own stock decrement, that the buyer never asked for.
  - **Which new order.** One the gateway places: `AttributionInput.from_agent`,
    an `agentProtocol` believed beside the gateway's secret
    ([§3.4](creation-records.md)), the signal that books the order "AI
    agent". Any other order is not looked at. Its own pay way does not
    matter: cash on delivery is refused too.
  - **Which earlier order.** Any order of this cart
    (`metadata["cart_snapshot"]["cart_uuid"]`, a `@>` lookup that
    `order_meta_ix` serves) in `OrderQuerySet.awaiting_online_payment()`: an
    ONLINE pay way, a payment that is not settled. A payment
    that FAILED or is PROCESSING is still awaited: a failed attempt does not
    end the payment ([§7.1.0](cancel.md)). The earlier order need not be an
    agent's. It stops counting when it is paid, canceled (by its buyer, staff
    or the sweep at the end of its hold).
  - **Where.** In `create_order_from_cart` alone, under the cart row
    lock and before the cart is validated. The lock is what serialises two
    agent orders racing for one cart: the second waits for it and then finds
    the first one's committed order.
  - **The answer.** `CartHasUnpaidOrderError`, which `OrderViewSet.create`
    answers as it answers `cart_empty`: `400`, `code`
    `cart_has_unpaid_order`, the message under `cart`. It names no order: an
    order's uuid opens a guest order, and the caller may hold only the
    cart's id.
  - **Before the stock.** The cart is validated by the service alone, after
    this refusal: when the earlier order took the last units, the agent is
    still told `cart_has_unpaid_order`, not `insufficient_stock`.
- **A repeated checkout resumes its cart's unpaid order** (#694,
  `order.checkout.resume`). The storefront's "Back, then order again" with
  nothing changed would otherwise place a second unpaid online order holding
  the same stock, with its own payment link.
  - **The same checkout.** `checkout_fingerprint`, an HMAC of what the
    shopper chose: the quote's `cart_digest` (lines, promotions, delivery),
    `amount_due`, the pay way, the loyalty points and gift cards redeemed, and
    every field of the shipping address. An online order stores it as
    `metadata["checkout_fingerprint"]`, with an HMAC of its own row's address
    beside it (`address_fingerprint`), so an order edited since (its owner, or
    staff) is not the same, and the cart lines it was placed for (`lines`,
    read when the payment settles, to clear them from the cart). The key is personal (`Order.PERSONAL_METADATA`).
  - **The order resumed.** `order_to_resume`: the one this checkout made, the
    latest if there are two, whichever was placed last, among
    `unpaid_orders_of_cart` (they hold their stock for an online payment, and
    are not an agent's: the gateway's are answered by their agent checkout or
    refused, above), not canceled, and still payable (`_still_payable`): a
    link already opened for it is reused until the expiry its provider applied
    (`payment_hold_expires_at`), however little is left, and only an order
    without one needs a window that still fits a new link of its provider
    (`payment_hold.window_closed` with `min_hosted_session`). One whose
    payment is processing is returned whatever its window: asking for its link answers that a payment
    is in progress (`payment_in_progress`), where a second order would ask
    the shopper to pay twice. One paid while the repeat waited for its lock is
    returned too, and asking for its link answers `order_not_payable`: it is
    paid, nothing is left to wait for. Its row is locked.
  - **When.** Under the cart row lock, before the cart is validated, since the
    order holds the cart's stock. The quote is priced only when the cart has
    such an order. A quote that refuses, another total or other contents are a
    changed checkout, answered by the creation that follows. Two identical
    checkouts racing end with one order. Every online payment settlement
    (`order.payments.cart_clear`: Stripe webhooks and read-back, Viva 1796 and
    read-back) locks the order's cart before the
    order row — the same lock order as checkout — and removes the paid order's
    lines inside the settlement transaction, so no checkout can land between a
    payment's commit and its cart cleanup (#839). A checkout waiting on a cart
    deleted by settlement is refused cleanly with `CartNotReadyError` (empty
    cart). The settlement helpers take the locked cart as a required argument
    (`stripe_settlement.settle_paid_checkout_session`,
    `viva_settlement.handle_payment_created`), and
    `PaymentSettlementService.handle_payment_succeeded` locks it itself, so no path can
    lock the order first. A guest who signs in while a payment page is open
    has the guest cart merged into their own and deleted
    (`CartService.merge_carts`, as a link's cart is merged into the
    shopper's own by `CartService.claim`); the guest's orders still awaiting an online
    payment move to the merged cart with the stock holds (their
    `cart_snapshot.cart_uuid`, under both cart locks, then the order locks),
    so the settlement clears the paid lines from the cart the shopper now has
    and a repeat checkout is judged against them. The settlement follows an
    order that moves while it waits, however often, for as long as one
    statement may wait (`DB_STATEMENT_TIMEOUT_MS`); then it raises
    `CartKeptMovingError` with nothing written, and the provider's next
    delivery settles the order. An order awaiting payment on either cart whose
    own cart no longer held all it ordered (the shopper took a line out after
    ordering) records the units that cart still held
    (`cart_snapshot.units_brought`), and its settlement takes no more: the
    same product in the other cart, or units added beyond those later, are not
    the order's (#1202). Lines are matched by product, as in a cart that was
    never joined: a brought line taken out and added again counts as the one
    it brought. A checkout that resumes the order drops that record under the
    same locks (`SameCheckout._resume_same_checkout`), whatever its payment
    state: the cart holds the order's lines again, and its settlement takes
    them. Two unpaid orders of one cart each count its units as theirs.
    A product both carts hold
    adds up, while it is in stock to at most the stock and the units of the kept
    cart's own unpaid orders (their units left the stock already); one only the
    other cart holds moves as it is while there is room. The destination
    cart keeps all its products. New products join in source line ID order up to
    `CART_MAX_LINES`. Products left out contribute no units to
    `cart_snapshot.units_brought` and their stock holds are released.
    The [next cart the shopper is shown](../error-contract.md#cart-capacity) says so, once.
    The merged cart
    keeps its own coupon unless that one would block its order, and only then,
    or with none, takes the other cart's if that one would not
    (`CouponService.merge`: `blocking_rejections` on the merged lines, for the
    kept cart's owner). An order whose lines already left its cart (a submitted
    slow payment) counts for neither (`CartService.orders_awaiting_on`).
  - **Writes to the cart meanwhile.** Whatever writes a shopper's cart lines
    takes the cart's row before any line (`Cart.lock_row`), as the merge does,
    so it comes before the whole merge or after it: adding a line, changing
    its quantity, setting the whole list and emptying the cart through
    `CartService.lock_cart`, removing a line through `CartLines.remove`, staff's
    writes of lines through `Cart.lock_carts_of`, an account's deletion (the
    erasure and the store admin's) through `Cart.lock_rows_of_accounts`, and a
    delete of carts (the sweeps' too) through `Cart.delete` and
    `CartQuerySet.delete`, which judges its filters again once it holds the
    rows. When a merge deleted the cart
    meanwhile, an add, a change, a whole list or an emptying goes on with the account's cart
    if the request names the account, and otherwise writes nothing and is
    refused, 404 `cart_not_found`. A removed line the merge added to the other
    cart's is answered `cart_item_forbidden`, never 204.
  - **The stock.** The storefront reserves before every order
    (`StockReservations.reserve_cart_stock`), and only the creation can tell a
    repeat from a changed checkout. Either way the units its replaceable orders
    took are the cart's: the order is resumed, or replaced and its units come
    back. So the reserve and the cart check
    (`validate_cart_for_checkout`) count them as available
    (`ReplaceableOrders.units`, read from the orders' own
    stock movements by `StockManager.units_held_by`, which the cancel uses
    too), and the reserve holds what is free, up to the line's quantity. A
    resume releases the hold.
  - **What a line of the cart can have** is one rule,
    `StockReservations.units_for_carts`: the free units (the stock without what
    other carts hold, below zero when they hold more than there is) and, for a
    line they do not cover, those of the replaceable orders; none of a product
    that is not sold. The cart check judges by it, and so do the lines a
    reminder offers back (`offered_lines`, `src/cart/checkout_reminder.py`),
    "order again" (`OrderReorder.reorder_to_cart`,
    `src/order/lifecycle/reorder.py`), and
    the cart's own quantity check (`CartLines`, `src/cart/lines.py`), so a line can go up to the stock and those units, and
    lowering one is never refused for stock (#1212). Each line of the cart's
    answer says it, so that no client works it out: `isPurchasable`
    (`Product.is_purchasable`) and `availableQuantity` (#1472). The unpaid
    orders are read once, and only when a line is short of free units: a line
    that is not short is told those alone.
  - **The answer.** The order, `201`, as for a repeat of an agent checkout.
    While its payment is undecided the order takes the repeat's own ads
    consent and browser data, language and newly accepted legal texts; one
    being decided or paid keeps its own. The storefront then asks for its
    payment link: a live one if the order has it, else a new one while its
    window fits one ([§4](payments.md)).
  - **One that spent something** is the same the second time: the cart is
    priced as if its order did not exist (below), so the coupon, the gift card
    and the points are there again, and are spent once.
  - **Not resumed**: an order left alone (below), which no answer is due for
    soon, and one of several that can still be paid (two carts merged at
    sign-in): one new order replaces them all.
- **A changed checkout replaces the cart's unpaid orders** (#694,
  `order.checkout.supersede`), whatever its own pay way: they are canceled in
  the transaction that creates it (`OrderCancellation.cancel_order`,
  reason `REPLACED_REASON`, silent to the customer, a staff note naming the
  new order), and their stock is what it takes first.
  - **Which orders.** `unpaid_orders_of_cart`, as for the resume, so an
    agent's is not touched. An agent's own order never gets here: it is refused
    above (`cart_has_unpaid_order`).
  - **Priced as if they did not exist**
    (`order.payments.unpaid_orders.ReplaceableOrders`, on the quote, the cart
    and at creation alike): the coupon uses they recorded and the first order
    they were do not count, their gift card money and points can be spent, and
    a gift they took is in stock. `supersede.replace` gives the stock, the
    card money and the points back in the creation's own transaction, before
    the new order takes them; the tasks `order_canceled` queues find nothing
    left. Units that did not come back undo the whole creation: the cart may
    hold another product now, and nothing else would notice. The coupon stays
    on the cart until its order is paid (`CouponService.clear_used`). The
    creation replaces exactly the orders its quote was made without, or runs
    again.
  - **What a shopper reads before the quote** is without them too
    (`cart.services.replaceable_orders`): `POST /giftcard/check` when the
    request addresses the cart (`X-Cart-Id`, or the signed-in shopper), and
    the points of `GET /loyalty/summary` (the signed-in shopper's cart).
    Without a cart, or on another one, both answer the ledger's balance.
  - **The gift cards are locked together**: the ones typed and the ones the
    replaced orders were paid with, in one statement by primary key, when the
    quote locks them (`GiftCardService.plan_redemption`). Two carts whose
    cards cross wait in line instead of deadlocking.
  - **An order canceled before it was paid used no coupon**, whoever canceled
    it (`order.closed_unpaid`): its redemption row stays, and no usage limit,
    first-order rule or offer list counts it. Paid is what the payment says
    (a charged `payment_status` that did not come after the cancel,
    `PAYMENTS_AFTER_CANCEL_KEY`), not whether the order was announced: an
    empty `confirmed_at` proves nothing.
  - **Only once nobody can pay them.** The provider is asked with nothing
    locked, so a creation that finds an open payment runs in three steps:
    1. The locked half runs every refusal, then `orders_to_replace` finds a
       payment that was not ended and everything rolls back
       (`AnotherRoundError`, never seen outside).
    2. `end_payments` reads every such payment, and only when nobody is
       paying any of them ends them and reads them back
       (*Ending a payment* below), then moves each order's
       `payment_hold_expires_at` to now. All the calls of one creation share
       `PROVIDER_SECONDS`; out of time is "could not be read".
    3. The locked half runs again. It cancels the order only if it still
       records the payment step 2 ended (`OpenPayment`); one opened meanwhile
       goes back to step 2, `MAX_ROUNDS` times at most. An order no link was
       ever opened for needs no provider and is canceled in the first run.
  - **Refused otherwise.** An earlier order that was paid or is being paid, or
    whose provider could not be read or did not confirm the end, is not
    canceled, and the new one answers
    **409** `{detail, error: {type}, code: "payment_in_progress"}` with
    `Retry-After: 10`. Nothing was created. Of several earlier orders, the
    ones ended before the one that could not be keep their ended payment and
    hold, and the next try reads them as ended. `error.type` is
    `invalid_order_data`, as for `total_changed`. A store that no longer
    holds the provider's credentials cannot ask: its orders are replaced once
    their hold and the grace have ended.
  - **Only while the answer is due soon** (`unpaid_orders.left_alone`). The
    refusal lasts until the sweep that follows the order's hold limit and
    grace (`payment_hold.answer_overdue`); while the sweep is switched off or
    not declared, until that limit and grace themselves, since no run will
    follow them. So the order is resumed or replaced for as long as it can be
    paid, sweep or none, and no cart waits for ever. After it, and at once
    for a charge of another amount that waits for the store's review and for
    a submitted slow payment, the earlier order is left alone: no provider is
    asked, it is never canceled, what it used stays used, it counts towards
    the unpaid limit, and the new order is placed beside it, with a staff
    note on both.
  - **A slow payment** (a bank debit: a Stripe session `complete` with its
    payment "unpaid") is recorded when its `checkout.session.completed` comes,
    or when the sweep or a changed checkout reads it first
    (`PaymentSettlementService.record_payment_submitted`). The order stays
    PENDING, so the sweep keeps reading it, and cancels it if the payment
    fails. Its lines and its coupon leave the cart at once, and its settlement
    takes nothing more (`CART_LINES_TAKEN_KEY`). The mark
    (`PAYMENT_SUBMITTED_KEY`) names its Checkout Session and is written, under
    the order's lock, only while the order still holds that session: a late
    answer about an older one says nothing of the link opened since, which can
    still be paid. One that says the older session was *paid* still settles
    the order. A new payment link takes the mark off.
  - **Two at once.** Two different checkouts of one cart both end the earlier
    link (the provider's cancel can be repeated); the cart lock orders them,
    and the second replaces the first one's order too. The same changed
    checkout sent twice resumes the order the first one made.
  - **A crash between the provider and the commit** leaves the earlier order
    unpaid, with its stock, no payable link and its hold ended. The same
    checkout resumes it and gets a new link while the payment window still
    fits one (`_still_payable`; a Stripe session needs 31 minutes); after
    that it replaces it, as a changed one always does. The sweep cancels it
    after the grace otherwise.
  - **A payment that lands after the cancel**, one the bank was still
    deciding, is booked on the canceled order: its webhook finds the order by
    its code or intent and `record_payment_after_cancel` keeps the order
    canceled, writes the note and has `ops.payment_after_cancel` mailed
    ([§7.1.0](cancel.md)). Staff refund it; the new order is not touched.

#### Ending a payment

`PaymentProvider.read_payment` says where an unpaid order's payment stands
(`PaymentStanding`): `ENDED`, `PAYABLE` with the provider's references of what
can be paid, `IN_PROGRESS` (paid or being paid, the answer due in minutes) or
`SUBMITTED` (a slow payment). `end_payment` ends those references and reads the
provider again; only `ENDED` lets the order be canceled. Staff who change how an
order is paid end its payment the same way ([§4.5](pay-way-change.md)).

- **Viva** (`src/order/payments/viva_payment_orders.py`). Retrieve order must
  read no code as Paid, and the codes' transactions
  (`GET /api/transactions/?ordercode=`) must hold none that did not end in
  error (`StatusId` `E`, a declined card). A Pending code is canceled with
  `DELETE /api/orders/{orderCode}` (Basic auth). The answer's body decides: an
  unknown code answers HTTP 200 with `Success: false`, `ErrorCode: 404`; a
  pending, an expired and an already canceled one all succeed (measured in the
  demo environment on 2026-12-06). So does a paid one, and it changes nothing:
  the code still reads Paid and the payment stands (demo, 2026-12-23), so
  `Success` does not show that the code was canceled: what is read after it
  decides. A cancel Viva refuses keeps the order open. Not measured:
  what the cancel does to a code while it is being paid (a 3-D Secure
  challenge), and whether `StateId` already reads 3 before the webhook, which
  came within a second of the payment. Nothing here assumes either:
  the transactions are read beside the state, no code that took money is
  canceled, and a payment that still lands is booked on the canceled order.
- **Stripe.** An `open` Checkout Session is expired and an open intent the
  order holds is canceled. Stripe refuses either once it is past that, and what
  is read afterwards decides. A `complete` session is ended only when its
  payment can no longer land.
- **No credentials any more**: nobody can ask, so the order counts as ended once
  its hold and the grace have.
