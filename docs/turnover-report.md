# Turnover report

A store's turnover for any range of days: the goods **and** the shipping and
payment-method fee it invoices, net of VAT, an order counted when it left the
store, less what went back. One definition serves the turnover page, its CSV and
XLSX, and the store dashboard's revenue and best sellers. Source:
`src/order/reporting/turnover.py` (the definition and every query),
`src/order/reporting/month_edges.py` (the documents myDATA has in another month,
"Receipts and months" below), `src/order/vat_snapshot.py`
(what it reads and how existing orders are filled in), `src/order/models/vat_line.py`
(`OrderVatLine`), `src/order/models/order.py` (`Order.shipped_at`, stamped in
`Order.save`), `src/admin/turnover.py` (the page and the exports),
`src/admin/turnover_receipts.py` (how the receipts section is laid out),
`src/core/templates/admin/turnover.html`, `src/admin/dashboard/store/queries.py` (the
dashboard reads `figures_between`), `src/admin/admin.py: MyAdminSite.get_urls` (the
four routes), `src/admin/navigation.py: store_sidebar` (the entry). The code wins
over this page.

## The definition

`net turnover = goods + shipping + fees - returns`, all without VAT, per bucket
(quarter, month, week, day, or the whole range), in the store's currency. VAT and
gross (`net turnover + VAT`) are reported beside it.

### When a sale is earned

The moment the order **left the store**: `Order.shipped_at`, for every payment
method alike. `Order.save` stamps it the first time the order is in a status of
`DISPATCHED_STATUSES` (`SHIPPED`, `DELIVERED`, `COMPLETED`, `RETURNED`,
`REFUNDED`), whichever path put it there (the service, the admin form, a carrier
event, a script): it is the one save they all share. A later status never moves
it.

Why dispatch and not payment or placement. A Greek store keeps accrual books
(ν.4308/2014): a sale is earned when the goods go, not on the day a courier
pays a cash-on-delivery order out, nor on the day an online payment cleared
before the parcel left. Counting a sale by its collection would restate past
months, since a cash-on-delivery payout can land weeks after the order.

It is also the VAT tax point. The VAT code (ν.5144/2024, ΦΕΚ Α' 162/11.10.2024)
art. 21 par. 1: «Όταν ο προμηθευτής των αγαθών αναλαμβάνει την υποχρέωση
αποστολής τους, η παράδοση συντελείται κατά τον χρόνο κατά τον οποίο αρχίζει η
αποστολή, εκτός αν […]» ([text](https://www.aade.gr/sites/default/files/2024-10/kodikas_fpa.pdf)).
What is cut is the exception for a supplier who also assembles or installs the
goods, where the delivery is when that work is finished.
The exception of par. 2(α) ties the tax to an invoice's issue date; a retail
receipt is not an invoice. When the receipt itself is issued is ΕΛΠ
(ν.4308/2014, ΦΕΚ Α' 251/24.11.2014) art. 13(α): «Σε περίπτωση πώλησης αγαθών,
κατά το χρόνο παράδοσης ή την έναρξη της αποστολής. Όταν η παράδοση των
πωλούμενων αγαθών γίνεται από τρίτο, το στοιχείο λιανικής πώλησης εκδίδεται μέχρι
το τέλος του επόμενου μήνα από την παράδοση.»
([text](https://www.e-nomothesia.gr/kat-forologikh-nomothesia/n-4308-2014.html)).
The article does not say who a third party is. Read by its words alone, a courier
who hands the parcel to the customer is one, and the receipt may then be issued up
to the end of the month after the delivery. That moves the date of the document,
not the tax point above, so the sale stays in the month the parcel left; such a
receipt is one of a later month in "Receipts and months" below. The platform does
not use that time: it issues the receipt when the parcel ships or, with movement
indication, before the pickup, which the rules for goods in movement ask for
(`docs/order/fiscal-movement-receipts.md`).
Both were read at those addresses on 23 December 2026.

Why dispatch and not the receipt's date. Most receipts are issued when the
parcel ships (`order.accounting.receipt_rules.receipt_issuable`), but a courier or
locker order's receipt carries the movement and is issued when its voucher is
created, up to five days before the pickup (`src/order/accounting/movement.py`,
`docs/order/fiscal-movement-receipts.md`, section 7.4). Until the parcel
leaves, that sale can still be undone: an order canceled before the pickup is no sale here, and in
myDATA its receipt is either canceled (`CancelInvoice`, a document never used)
or, when the courier could not stop the parcel or AADE refused the cancel,
stands with a credit document that reverses it in full; either way myDATA nets
to nothing for that order. Counting the sale from
the receipt's date would put it in a month before it was certain and take it
out again after that month closed. So when a voucher is created in the last
days of a month and the parcel leaves in the next, myDATA holds the receipt in
the earlier month and this report counts the sale in the later one. "Receipts
and months" below names each such order.

- An order that never shipped is not a sale: a pending one is not yet, a
  canceled one (paid and refunded, or unpaid) never is.
- A sale is **not** conditioned on its payment. `COLLECTED_PAYMENT_STATUSES`
  (`COMPLETED`, `PARTIALLY_REFUNDED`, `REFUNDED`) is the only set a refund can
  follow; `AWAITING_PAYMENT_STATUSES` (`PENDING`, `PROCESSING`, `FAILED`) on a
  shipped order is cash on delivery in transit. Its `amount_due` is reported
  apart as `awaiting_collection` and falls out of it when the courier pays.
  Collecting changes no past bucket.
- A parcel the customer refused closes the order unpaid: on `RETURNED`,
  `Order.save` settles `payment_status` to `CANCELED`
  (`Order.settle_unpaid_payment`) and stamps `Order.closed_unpaid_at`, once.
  The sale stands in the month it shipped and is reversed, whole, in the month of
  that moment. A gift card or points the order was partly paid with change
  neither the total nor the month: what went back before the parcel counts in
  its own month and is left out of the reversal, and what is given back later is
  already in it.

### What a sale is worth

The order's `OrderVatLine` rows: goods net (one row per `OrderItem`, at the rate
and the discount snapshotted on it), shipping net and fee net (apportioned over
the goods' rates by value, largest remainder), and the VAT of each. They are
written once, when the order is created, by
`order.accounting.taxation.order_vat_lines` (`write_vat_lines`, called at the end of both
creation paths in `CheckoutService`), the same function the PDF receipt, the
`Invoice` row and the myDATA payload derive their lines from, so a figure cannot
disagree with the receipt. A zero-gross line has no row, as on the receipt. A
later change to a product, a VAT row or a promotion rewrites nothing.

- **Shipping and the payment fee are turnover** (art. 78(b) of Directive
  2006/112/EC: incidental costs are part of the taxable amount; they are separate
  lines on the receipt). They are in their own columns, so a reader can still
  take them out.
- **Promotions, coupons and the loyalty redemption** reduce the net on the lines
  they were granted on (`OrderItem.discount_allocation`).
- **A gift card** is a payment instrument, never an allocation
  (`order.checkout.discounts`): an order paid by gift card is turnover in full when it
  ships. Selling the card is not an `Order` and is not turnover.
- A manual edit of an order's lines in the admin after creation does not rewrite
  its rows, like it does not rewrite `amount_due`.

### Returns

Money that went back, in the month it went back:

| Source | When | Sign |
|---|---|---|
| `PaymentTransaction` kind `REFUND`, its goods part only | `created_at` | + |
| `PaymentTransaction` kind `REFUND_REVERSAL` (a refund the provider reported failed), its goods part only | `created_at` | - |
| `GiftCardTransaction` kind `REFUND_CREDIT` | `created_at` | + |
| `PaymentTransaction` kind `CHARGEBACK` with a `ChargebackDecision` `goods_returned`, its goods part only | `decided_at` | + |
| A shipped order that closed unpaid (`closed_unpaid_at`), whole | `closed_unpaid_at` | + |
| Of that, the `REFUND_CREDIT` rows, the goods part of refunds (by lines, of a payment that never paid the order) and of the lost disputes decided as goods returned, from before it closed | `closed_unpaid_at` | - |
| The sale of such an order put back, because its customer had kept the goods (`docs/order/kept-goods.md`), whole | `sale_restored_at` | - |
| The sale put back of an order that never closed: the goods parts of what had given its payment back (`CreditAllocation.sold_again_at`), if it had left by then | `sale_restored_at` | - |
| Of either, what has gone back of the sale until then and had not been taken off in its own month | `sale_restored_at` | + |

The first four count for an order that closed unpaid only up to that moment, and
again from the moment its sale was put back. Of one whose payment had all gone
back (`docs/order/kept-goods.md`), what gave that payment back keeps its own
month, and what went back of the cash before the step counts with the step: it
had been money above the sale, and counted nothing. An order canceled before it
left had no sale to reverse: once put back it counts as shipped from then
(`Order.shipped_at`), so its sale comes in there, the close takes nothing off,
and no return from before the step counts in its own month
(`order.reporting.turnover._counts_by_itself`). What a provider reports later of
a payment before the cash changes nothing.

These are the facts the myDATA credit documents are created from
(`order.accounting.credit_documents.create_pending_credits`). A chargeback is a return only
when staff decided the goods came back. Points restored are not counted: a
loyalty redemption is a discount already taken off the sale. A return whose
order never shipped is not counted (the sale it would reverse was never earned).

**Only the goods part of a provider refund is a return.** A refund pays a
duplicate payment back first, and that part is no return of the sale: it gets no
credit document and takes no room on the receipt (`order.accounting.credit_allocation`,
`docs/order/fiscal-credit-vat-split.md`). Turnover reads each refund's goods from
`CreditAllocation.goods_claimed`, which is written once when the money is claimed
or booked and never scaled afterwards, capped to what the refund really moved
(`order.reporting.turnover._ledger_goods`). A refund with no allocation at all (not decided
yet) counts whole. A provider reversal takes the
duplicate part back first and then the goods, as `Overcharge.goods_returned`
does: after reversing `c` the refund stands for `max(min(goods, paid - c), 0)`, and
the reversal row counts the drop, in its own month. A reversal with no refund row
counts whole.

**A past month never moves.** Each figure is read from append-only ledger rows
(`created_at`, a refund and its one reversal per provider reference) and the fixed
`goods_claimed`. The allocation rows themselves are rewritten in place when a
refund is reversed (`credit_allocation.records.scale`), so nothing reads their amounts or
rates per month. Known limit: a refund that is *undecided* when a month closes
(booked while another claim is still PENDING) counts whole until it is decided,
and then drops its duplicate part in the month it was booked.

Gift-card `REFUND_CREDIT` counts whole: a gift card is payment the receipt holds
and has no duplicate-payment part. A chargeback counts for its goods, by the same
`goods_claimed` (`order.reporting.turnover._disputed_goods`): not what it took
of the money above the sale, the second of two payments that were both disputed for
one, which would take the same sale off twice. Its goods count also where the receipt had no
room to credit them, and a chargeback not decided yet counts whole.

A refund is gross money, not a list of lines. It is brought to net and VAT pro
rata over the receipt, as a credit document does:

```text
returned net   = round(goods * order net / receipt gross, 2)
returned VAT   = goods - returned net
receipt gross  = the order's OrderVatLine net + VAT
```

Refunding the whole receipt returns the whole sale, shipping and fees included
(to the cent per refund: several partial refunds of one order can differ from the
receipt's cumulative credit by a cent, because `credit_breakdown` needs the
receipt rows and is not reproducible in a set-based query).

### Buckets, comparison, breakdowns

`figures(start, end, bucket, group_by=None)` takes local days, both inclusive;
`figures_between(first, last, ...)` takes the aware span the dashboard needs.
Buckets are `Bucket.QUARTER`, `MONTH`, `WEEK` (from Monday), `DAY`, or `None` for
the range as one row. An empty bucket is a row of zeros. They follow
`settings.TIME_ZONE`, the current timezone of every request, so midnight Athens
time starts the next bucket and a year (DST included).

`figures_with_prior_year` runs the same range a year earlier; a prior bucket lines
up with a current one by `a_year_earlier(day)` (29 February becomes the 28th).

`group_by` (`GroupBy`: payment method, category, product, channel, VAT rate)
returns one row per group (and bucket), biggest first, as **sales before
returns**: a refund is not split by product, category or rate. Product and
category count goods lines only, because shipping and fees have no item. Payment
method is the order's `pay_way_key` snapshot, channel its `OrderAttribution.source`
(none: no source recorded; empty: a direct visit).

`units` is the quantity of goods lines that have a row (a free gift has none).
`average_order_value` is gross sales per order.

## Receipts and months

myDATA groups a document by its issue date, this report by the day the parcel
left or the money went back. `order.reporting.month_edges.month_edges(start, end)`
names the documents the two put in different months, as seven lists:

| List (`Edge`) | Which | Counted in that month by |
|---|---|---|
| `NOT_LEFT` | receipts issued in the month for parcels that had not left by its end | myDATA |
| `EARLIER_RECEIPT` | parcels that left in the month, and sales put back in it, on a receipt from an earlier one | the report |
| `NO_RECEIPT` | the same, whose receipt is from a later one, or that have none | the report |
| `LATE_RECEIPT` | receipts issued in the month for parcels that left in an earlier one | myDATA |
| `CANCELED` | receipts issued in the month and canceled in myDATA, their parcel never sent | neither |
| `CREDIT` | credit documents issued in the month for a return of another | myDATA |
| `RETURN` | returns of the month whose credit document is from another | the report |

Take off the month's total in myDATA what only myDATA counts, add what only the
report counts, and the result is the report's month
(`tests/integration/order/test_month_edges.py` holds it to that). A credit
document works the other way round: it lowers a total.

- **The month** is the calendar month in the store's timezone, cut to the range
  asked for. In a range of several months each is compared on its own, so an
  order whose receipt is from February and whose parcel left in March is in
  February's `NOT_LEFT` and in March's `EARLIER_RECEIPT`: it is a difference in
  both, and over the whole range the two cancel out. Of a month the range cuts,
  only the days inside it are compared, although a list's name says "month".
- **A sale put back** (`Order.sale_restored_at`): the receipt issued since is
  compared with that moment, not with the day the parcel left, and so is a
  credit document issued since for what went back before it. The parcel itself is
  compared with the receipt it left on, also when another took its place. The sale
  as it came in again is compared with the receipt in force: when that one is of
  another month or missing, the order is in `EARLIER_RECEIPT` or `NO_RECEIPT` for
  the month it was put back, worth what the report counted then. Of an order that
  was canceled before its parcel left, the first receipt and its credit stay in
  `NOT_LEFT` and `CREDIT`, as before: nothing had left under them.
- **The dates** are `Invoice.issue_date` and `RetailCredit.issue_date` (already
  dates), the local day of `Order.shipped_at`, and for a credit document the
  moment this report counts its return: the refund's `created_at`, the gift
  card's `REFUND_CREDIT` row, the chargeback's `decided_at`, and for the
  settlement of a closed order `closed_unpaid_at` or, for one that was paid, its
  last refund. A credit document for value given back after an order closed unpaid
  has `closed_unpaid_at` too, when the report took the whole sale back. A credit document of an order that never left has no such moment: the
  report counts neither the sale nor its return.
- **The documents** are the ones the platform issues for an order that carry a
  value: the retail receipt (11.1) and its credit document (11.4), once
  registered and while not canceled in myDATA. A receipt myDATA has not
  registered counts as none. The return receipt (10.2) carries quantities
  only and is in no list. An invoice order has no document here (the store
  issues its invoice outside the platform), so it never waits for a receipt.
- **The amounts** are the document's own, except for the two lists of parcels,
  which sum the sale as this report counts it.
- **A sale refunded in full before its receipt** never gets one
  (`receipt_rules.fully_refunded_before_receipt`). When the money went back in
  the month the parcel left, the report counts nothing for it there either (or
  the cent the provider never captured, when the payment was a cent short), and
  it is in no list. Money captured after that month, or after the report's last day,
  does not count towards what had to go back. When it went back in another month, the parcel is in
  `NO_RECEIPT` for the month it left, where the report does count the sale.
- **When it shows.** Only when the store has a receipt of its own in the range,
  or a list names one of its documents. A receipt is the store's own once myDATA
  registered it, also if it was canceled since. A store that issues its receipts
  outside the platform sees nothing, even if it holds receipts that were never
  sent. Parcels without a receipt are listed from the day of the store's first
  registered receipt, and, once it no longer issues through the platform
  (`MyDataConfig.is_ready`), up to its last.

What the lists do not name, and the sums above therefore miss: the return
itself of a refund made before the receipt was issued (the receipt is issued for
the rest, or not at all, and there is no credit document), when it is not in the
same month as the sale; a return whose credit document is not issued
or not registered yet, and a refund the provider reversed. A return's net and
VAT can also differ from its credit document's, though its gross does not: this
report spreads a refund over the whole order, a credit document for a refund by
lines carries those lines' rates ("Returns" above).

## Where it shows

Store admin, `Sales -> Turnover` (`admin:turnover`, `admin/turnover/`). Query
parameters, validated by `admin.reports.FilterForm` (`src/admin/reports.py`): `start`, `end` (ISO dates),
`bucket`, `compare` (`year` or empty), `group`. Absent parameters take their
defaults (this year to date, by month, against last year, no breakdown); a
parameter that is present and empty is kept. The page shows eight totals, a bar
chart (`order.reporting.turnover` rows through `admin.dashboard.base.bar_chart`, Unfold's
`chart/bar.html`), the period table and the breakdown table. An invalid request
renders the form with its errors; a range that would draw more than
`MAX_PAGE_ROWS` rows is refused on the page only.

Exports share the page's columns (`admin.turnover._columns`) and its form, so
they answer 400 where the form refuses, and have no row cap:

- `admin:turnover-csv` (`admin/turnover/export.csv`): the periods, or the
  breakdown in long form (a row per bucket and group) when `group` is set. Plain
  figures (`1234.50`, ISO periods `2026-10`, `2026-Q4`, `2026-W41`), a UTF-8
  byte-order mark so a spreadsheet reads the Greek headings.
- `admin:turnover-xlsx` (`admin/turnover/export.xlsx`): the same on sheet one and
  the breakdown on a second sheet, written with `openpyxl` in write-only mode;
  money cells are numbers with a `#,##0.00` format. When the range has receipts
  to compare, a last sheet holds the seven lists.
- `admin:turnover-receipts-csv` (`admin/turnover/receipts.csv`): the seven lists
  in long form, each document with its order, MARK, dates and amounts, and a
  closing row per list with its count and sums. 404 when there is nothing to
  compare.

The page shows the lists below the breakdown: a summary of all seven, then a
table for each that is not empty, cut at `MAX_PAGE_ROWS` with its full total.

The permission is `order.view_turnover_report`, declared on `Order.Meta` and
granted by `tenant.auth_backends` to store ADMIN and OWNER (a custom permission
goes to the roles that get the full action set) and to platform superusers.
STAFF get 403 and no sidebar entry.

Money is formatted with the store's currency (`admin.displays.money`, from
`Tenant.default_currency`; the platform default on a page that belongs to no
store). `Tenant.default_currency` offers only `settings.DEFAULT_CURRENCY`: every
money path works in it and nothing converts.

The platform admin has no cross-store view: a store's figures are read inside its
own schema.

## The dashboard

`src/admin/dashboard/store/queries.py` reads the same module: `overview` (revenue
and its prior period, orders sold) and `sales_series` (revenue per bucket) call
`figures_between`; `best_sellers` counts units of orders with `shipped_at` in the
period. Revenue there is net turnover. The cached queries depend on
`TURNOVER_MODELS` (the order, its VAT lines, the ledger, chargeback decisions and
gift-card transactions), so a refund clears them.

## The snapshots

`OrderVatLine` and `Order.shipped_at` were added by `order` 0094; `order` 0095
filled existing orders: VAT lines from the same `order_vat_lines` (on the
migration's historical models: `tests/integration/order/test_migration_turnover_snapshots.py`)
and `shipped_at` from the order's history (the first status change into a
dispatched status; an order with no such row takes its last status change, then
its creation). An order whose receipt cannot be derived is named and skipped,
never guessed. `manage.py backfill_turnover_snapshots --all-tenants` fills any
order that still lacks a snapshot; it is idempotent. The seeded demo orders
(`src/devtools/demo_orders.py`) write both snapshots, and a `REFUNDED` demo
order gets its charge and refund ledger rows
(`src/devtools/demo_account/seeding.py: _seed_refund`).

`Order.closed_unpaid_at` was added by `order` 0139, and 0140 filled the orders
that had closed before it (`src/order/closed_unpaid_backfill.py`): every order
whose payment is `CANCELED`, and every parcel that came back with cash to collect,
no money on the ledger and a settled refund onto gift cards and points, unless the
order was marked paid (`payment_method`) or the parcel was delivered first: its
cash may have been collected, so it is named and left. Until
then the report told such an order by its payment status, and giving back the
card or the points changed that status, so its sale was counted again. **The
report of a month from before the fix can therefore change once**: the month the
parcel came back shows the whole sale taken back, as it did before the card or
the points were returned, and the month they were returned no longer shows the
gift card's amount. An order nothing decides (no money on the ledger and no such
refund) is named and left as it is. The same step puts the payment of an order
that is still open, and that the previous release marked refunded with its cash
not collected, back to `PENDING`: the courier's payout is recorded again, and a
parcel that comes back closes the order unpaid. One already delivered is named,
since its payout may have come while it could not be recorded. `manage.py
backfill_closed_unpaid --all-tenants` does the same for the orders the previous
release changed during the rollout; `--dry-run` lists them and writes nothing.

## Performance

Three queries for a range however many orders there are, one per breakdown: the
sales over `OrderVatLine` joined to `Order` (filtered on `Order.shipped_at`,
indexed `order_shipped_at_ix`, then the lines through their `order` foreign key),
the orders and what is awaiting over `Order`, and one `UNION ALL` of the
return sources (`tests/unit/order/test_turnover.py::TestQueries`; the goods of each refund
are correlated subqueries inside it). The receipts section adds four (one alone
in a store with no receipts of its own). The figures are not cached on the page: it is opened rarely.

## Tests

`tests/integration/order/test_closed_unpaid.py` (refused parcels with gift cards and points, both orders of events, the backfill), `tests/integration/order/test_turnover_returns.py` (duplicate payments, reversals, month stability through the real ledger paths), `tests/unit/order/test_turnover.py` (definition, rounding, basis, returns,
buckets, prior year, breakdowns, timezone edges, query count),
`tests/integration/order/test_month_edges.py` (the seven lists at a month's edge),
`tests/integration/admin/test_turnover_receipts.py` (how the page and the exports
show them),
`tests/integration/order/test_vat_snapshot.py` (the snapshots, both creation
paths, the backfills), `tests/integration/order/test_migration_turnover_snapshots.py`,
`tests/integration/admin/test_turnover_page.py` (permission, form, page, CSV,
XLSX, sidebar), `tests/unit/admin/dashboard/test_store_queries.py` (the dashboard
reads the same figure), `tests_mt/test_turnover_isolation.py` (one store's sales
are not in another's).
