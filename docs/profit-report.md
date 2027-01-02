# Management profit report

What the store earned after what it cost to earn it, shown to the store OWNER only. Read this before you add
a cost or a fee input to the report, or change who sees it.

It is **management profit**, not the statutory or tax profit of ν.4308/2014. That one comes from the books
(opening stock plus purchases less closing stock, payroll, depreciation, financial items), which the platform
does not record.

| File | What it does |
|---|---|
| `src/order/reporting/profit.py` | The definition and every query |
| `src/admin/profit.py`, `src/core/templates/admin/profit.html` | The page and the two exports |
| `src/order/models/expense.py` | Expenses |
| `src/order/models/item.py`, `src/order/models/payment_transaction.py` | Unit cost and fee |
| `src/order/payments/payment_fees.py`, `src/order/webhooks/viva/payments.py` | The provider fees |
| `src/tenant/role_scopes.py` | Who may see it |

## The definition

```text
  net revenue                      order.reporting.turnover: sales less returns, net of VAT
- cost of goods sold               units that shipped, less units restocked
= gross profit
- payment fees                     what the providers charged
- delivery costs                   expenses of the SHIPPING category
= contribution
- other expenses                   every other expense category
= operating profit
```

Every figure is the store's own record. Nothing is estimated, and what is not recorded stays visible instead
of reading as zero.

## Net revenue

It is `order.reporting.turnover` ([turnover-report.md](turnover-report.md)): the same sales, returns,
shipping and fees in the same periods, so the two reports cannot disagree. A sale is earned when the order
leaves the store (`Order.shipped_at`).

## Cost of goods sold

| Units | Counted as | In the period of |
|---|---|---|
| Lines of an order that shipped | `+ OrderItem.unit_cost x quantity` | `Order.shipped_at` |
| Restocks made by `OrderItem.refund` | `- unit_cost x StockLog.quantity_delta` (`StockLog.order_item`) | The restock |
| Restocked units the customer turned out to have kept (`order.lifecycle.kept_goods`) | `+ unit_cost x` (restocked units less `OrderItem.refunded_quantity`, never below zero) | `Order.sale_restored_at` |

- A return that was not restocked is a write-off and keeps its cost.
- A cancel restocks by product and names no line, so it never reverses a cost.
- Kept units count by the line, whatever the shelf still held to take off. A restock recorded with no
  `StockLog.order_item` took no cost off, so it brings none back.
- A line with **no recorded cost** (`unit_cost` is null) adds nothing and is reported as `goods_uncosted`.
  A cost of zero is a recorded cost.

`OrderItem.save` copies `unit_cost` from `Product.cost_price` when the line is created, exactly like
`vat_rate`. Every creation path goes through it: checkout, a promotion's gift line, the admin, a script.

- Editing the product's cost later never restates a sale.
- A caller that states a cost keeps it.
- A line with no cost stays null and is never backfilled, because a cost copied onto a past sale would be a
  guess.

**Cost coverage** is `goods_costed / (goods_costed + goods_uncosted)` over the net goods sold (the `GOODS`
`OrderVatLine` rows, split by whether their item has a cost). Until it is 100%, gross profit, contribution
and operating profit are an upper bound, and the page says so.

## Payment fees

`PaymentTransaction.fee`, summed in the period of the row (`created_at`). `fee_source` names the provider
report it came from (`PaymentFeeSource`). A fee and its source are set together, and a fee is never negative
(a CHECK).

A null fee means "not reported". It adds nothing and lowers the **fee coverage**: the share of online
payments (CHARGE rows), by value, that have a fee.

**Stripe** (`payment_fees.py`): the `fee` of the charge's balance transaction, reached through dj-stripe.

- The `handle_stripe_charge_fee` webhook handler writes it on `charge.succeeded` and `charge.updated`
  (`record_stripe_charge_fee`).
- `record_stripe_fee_for_intent` writes it after `payment_intent.succeeded` books the payment, because
  Stripe orders its events freely.
- A fee in another currency than the payment is left unreported.

**Viva** (`_handle_transaction_price_calculated`): event 1799, *Transaction Price Calculated*, field
`TotalCommission` (interchange, ISV fee and Viva's own fee, in major units of `CurrencyCode`).

- `Interchange` is not read, because Viva's samples disagree on its sign.
- It is verified like every Viva event (Retrieve Transaction with the store's credentials, one of the order's
  own order codes) and deduplicated on `VivaWebhookEvent`.
- A commission whose transaction cannot be verified, or belongs to another order, is not kept.
- Viva does not say whether 1799 arrives before or after 1796, which books the charge. A commission for a
  payment the ledger does not hold yet is kept in `PendingPaymentFee` and written onto the row when
  `PaymentLedger` records it. The event is answered `200` and needs no retry.
- A pending fee whose payment is never booked is deleted after `PENDING_PAYMENT_FEE_RETENTION_DAYS` (90).
- Whether a refund carries a commission event of its own is not verified.

### Subscribe a store to event 1799

Each store that takes Viva payments must subscribe the event in its own Viva dashboard. Without it, the fee
is "not reported". Viva takes one event type per webhook, and the same URL serves every event
([Viva's page](https://developer.viva.com/webhooks-for-payments/transaction-price-calculated/)).

1. In the live Viva account, open Settings, API Access, Webhooks.
2. Click Create Webhook.
3. Enter the store's webhook address, the one already used for Transaction Payment Created (the store host
   followed by `/viva-wallet/webhook/`).
4. Click Verify and wait for the confirmation.
5. Choose the event type Transaction Price Calculated.
6. Tick Active and save.
7. After the next card payment, open the profit report: that payment shows a Viva fee instead of "fee not
   reported".

To confirm a subscription, check the store's first real 1799: its `VivaWebhookEvent` row and the logged
`CurrencyCode`, `TotalCommission`, `Interchange` and `IsvFee`.

## Delivery costs and other expenses

These are `Expense` rows (`amount_net`, by `Expense.date`).

- A carrier's invoice is the `SHIPPING` category (`DELIVERY_EXPENSE_CATEGORIES`).
- Every other category is an operating expense.
- `vat_amount` is kept for the accountant and never counted.

## Breakdowns

By product, category, payment method, channel or VAT rate (`GroupProfit`). A breakdown counts goods only,
before returns, over the lines that carry a cost. Fees, returns and expenses belong to the store or the
order, not to a line, so they are not split.

## Where it shows

- Store admin, Sales, then Profit (`admin:profit`). It takes the filters of the turnover page (`start`,
  `end`, `bucket`, `compare`, `group`) and exports CSV and XLSX.
- Sales, then Expenses, is the model's own admin page.

## Who sees it

Only the OWNER (`tenant.role_scopes.OWNER_ONLY_PERMISSIONS`, applied in
`tenant.auth_backends._permissions_for_role`):

- `order.view_profit_report`, the four `Expense` permissions and `product.manage_cost_price`.
- ADMIN keeps every other store permission, the turnover report included. STAFF are denied these too.
- Platform superusers pass every check.

Where `Product.cost_price` is hidden from everybody else:

| Place | How |
|---|---|
| Product form | `ProductAdmin.get_fieldsets` adds the field only for a holder of `product.manage_cost_price`, so a crafted POST cannot write it |
| Catalogue files | In a file only when an OWNER asks for it, and then only a holder can download it ([catalogue-files.md](catalogue-files.md)) |
| Product history table | Excluded (`COST_PRICE_FIELDS`), because anyone who can change the product sees that page |
| API | In no serializer |

`OrderItem.unit_cost` is `editable=False` and in no serializer or fieldset.

An admin that reads a deferred money field must load it up front, because django-money reads the amount
straight from the instance dict (`ProductAdmin.get_queryset`).

## Performance

Six aggregate queries on top of turnover's three, a constant number however many orders there are
(`tests/unit/order/test_profit.py` expects nine).

## Tests

| File | Covers |
|---|---|
| `tests/unit/order/test_unit_cost_snapshot.py` | The cost copied onto a line |
| `tests/unit/order/test_profit.py` | The definition, coverage, restocks, query count |
| `tests/integration/order/test_payment_fees.py` | The ledger fee, Viva 1799, Stripe |
| `tests/integration/admin/test_profit_inputs_permissions.py` | Who sees what, the expense admin, the cost price field |
| `tests/integration/admin/test_profit_page.py` | The page and the exports |
