# Product pricing: the EU Omnibus prior price

Any price reduction a customer is shown (a struck-through "was" price, a
"-N%" badge, an "offer" label) must state the **prior price**: the lowest
price the product was offered at in the 30 days on sale before the reduction
began.
This page is the reference for how the API records and decides it. The code
wins over the page; every claim names its file.

The rule is the strictest common denominator of Greece (art. 9ι of Law
2251/1994) and Cyprus (art. 45 of Law 112(I)/2021), so no per-country switch
exists:

- the reference is fixed when the reduction starts, never rolling;
- the announced percentage is computed from that prior price (CJEU C-330/23),
  never from the undiscounted list price;
- **a price counts only while the product was on sale** (in stock, active and not
  deleted): nobody was offered the others. Time off sale does not count
  towards the 30 days either, so they reach back over it to 30 days on sale,
  and the reference is the lowest price of all of them (Commission notice
  2021/C 526/02, section 4.2). They count from the start of their first day in
  the store's time zone (`TIME_ZONE`), so a price that ended that morning
  counts, whatever the hour the reduction starts at: a lower earlier price is
  always allowed (section 2.1);
- a product on sale for less than 30 days in all announces nothing, and
  neither does one that was not on sale at any moment of the 30 days before
  the reduction: the price it had before that is not "the lowest price in the
  30 days before the reduction", which is what the page, the emails and the
  feeds call the reference;
- a reduction starts when shoppers can buy at it, never while the product is
  off sale;
- progressive uninterrupted reductions keep the reference from before the
  first one, but only within 60 days of it; any price increase breaks the
  chain;
- a reduction that stops, even for a day, ends the episode, and the next one
  is new with a new reference;
- less than 30 days off sale do not end a reduction whose price is the same
  when the product returns; a lower price then is a new reduction, because
  the progressive rule holds only without interruptions;
- there is no exemption for perishables, and the granularity is the Product
  (sibling products of a `ProductVariantGroup` each have their own price).

B2B wholesale prices are outside consumer law and are not tracked: the
records follow the consumer price only.

## What is recorded

| What | Where | Source |
|---|---|---|
| `ProductPriceSpell`: one period during which a product's consumer **gross** unit price was constant and shoppers could buy the product, or could not (`on_sale`), throughout (`valid_to` null = current). Append-only; the only mutation is closing the current spell. | table | `src/product/models/price_spell.py` |
| `Product.effective_price`: the gross price a customer pays now. | stored column | `src/product/models/product.py` |
| `Product.prior_price`: the frozen reference, null when nothing may be announced. | stored column | same |
| `Product.reduction_started_at`: when the reduction in force began. Set with `prior_price` null means "reduced, but nothing may be announced". | stored column | same |

The tracked price is `Product.final_price` (price plus VAT minus the
markdown) minus what the **unconditional automatic promotions** take off one
unit. Those three columns are derived: `HistoricalRecords` excludes them, and
nothing outside `src/product/pricing/service.py` writes them.

A promotion counts as a price reduction only when it needs nothing from the
basket: automatic, a percentage off products, categories or the whole order,
without a ceiling, with no minimum quantity or subtotal, no first-order
restriction and no per-customer limit (`promotion.offers.REDUCES_PRICE`). Every
cart takes at least such a percentage off each unit, whatever else it holds
([`docs/promotions.md`](promotions.md)), so the page never shows less than a
cart charges. "10% off everything" is a general announcement, and the earlier
price is then due beside the price of each product (section 2.2).

A fixed amount, or a percentage with a ceiling, is given once per order: with a
second piece or another product of it in the cart the unit costs more than the
page would say, so it records nothing. Conditional promotions, buy-X-get-Y,
gifts and free shipping are deals on a basket, not a price a product is offered
at, and record nothing. A code records nothing either, although one shown to
every shopper is a price reduction by the Commission notice (section 2.3): an
open gap (#1366).

An order-wide promotion does not put every product "on offer": the filter
(`onOffer`), the discounted rail and the badge (`offer_kind`) stay with
markdowns and promotions on products or categories. The offers of a product
(`GET /api/v1/promotions/product/{id}`) leave out the ones its price already
holds (`promotion.product_offers`), so none is read as a second discount; the
Code of Conduct (ΦΕΚ Β' 1140/2025, par. 38) bars saying that a discount is
already in the price.

The amount is computed by the cart's own rules over a one-line cart
(`PromotionEngine.single_unit_discount`), so a listing and the cart agree to
the cent.

## How a reduction is decided

`src/product/pricing/evaluation.py` holds the rule as one pure function,
`evaluate_reduction(spells, is_reduction, episode, now)`.
It returns the episode in force or `None`:

- `is_reduction` is a markdown (`discount_percent > 0`) or an unconditional
  promotion lowering the price;
- a new episode starts at `now`, if the product is on sale: the reference is
  the minimum price of the on-sale spells, counted back from the start until
  they hold 30 days, and to the start of that day; none if they never do, or if the latest of them ended 30
  days before the start or earlier; no episode if the price is not below that
  minimum;
- an episode in force holds while every change of the price **shoppers saw**
  since its start was a drop, each within 60 days of the start and not after
  time off sale, the product was never off sale for 30 days, and the price
  stays below the reference. Otherwise it ends and a new one is anchored. What
  the price does while the product is off sale changes nothing: the one it
  returns at decides;
- `announced_discount_percent(prior, current)` is the floor of the drop from
  the prior price.

`constants.py` next to it holds the 30 and 60 days: statutory numbers, not
deployment settings.

### The cases

Every surface reads the same stored columns, so a case has one answer: the
product page, lists, search hits and the search index carry it as the fields
under "API" below; a feed's sale price, the page's structured data, a
newsletter card and an email name the same earlier price, or none. Each case
is a test (`tests/integration/product/pricing/test_earlier_price_table.py`,
which reads the amounts from this table). VAT is 24%; the product costs 10.00
before VAT, **12.40** to the customer, and was on sale for 60 days before the
case; "made off sale" means it spent them off sale. "Order-wide" is an
automatic promotion of 10% off the whole order. The last column is the
favourites notification the case ends with; a promotion sends none.

| Case | What happens | Price now | Earlier price | Percent | Customers are told |
|---|---|---|---|---|---|
| `order-wide` | order-wide starts | 11.16 | 12.40 | 10 | nothing |
| `order-wide-ended-then-markdown` | order-wide ends; the next day a 5% markdown | 11.78 | none | none | now 11.78 |
| `order-wide-long-ended-then-markdown` | order-wide ends; 31 days later a 5% markdown | 11.78 | 12.40 | 5 | from 12.40 to 11.78 |
| `order-wide-fixed-amount` | 5.00 off the order | 12.40 | none | none | nothing |
| `order-wide-with-a-ceiling` | order-wide, at most 3.00 | 12.40 | none | none | nothing |
| `order-wide-with-a-condition` | order-wide with a minimum amount or quantity, for a first order, limited per customer, or with a code | 12.40 | none | none | nothing |
| `order-wide-without-this-product` | order-wide leaves the product's category out | 12.40 | none | none | nothing |
| `order-wide-then-cut` | order-wide runs, price to 8.00 | 8.93 | 12.40 | 27 | from 12.40 to 8.93 |
| `order-wide-beside-another` | order-wide runs; half off another product starts, and the two do not combine | 11.16 | 12.40 | 10 | nothing |
| `off-sale-raised` | off sale, price to 20.00 (24.80); 40 days later back with a 60% markdown | 9.92 | none | none | now 9.92 |
| `off-sale-raised-briefly` | the same with 10 days off sale | 9.92 | 12.40 | 20 | from 12.40 to 9.92 |
| `off-sale-lower-price-before` | 11.16 for 40 days, 12.40 for 25, off sale for 10; back with a 20% markdown | 9.92 | 11.16 | 11 | from 11.16 to 9.92 |
| `never-on-sale-before` | made off sale; put on sale with a 20% markdown | 9.92 | none | none | nothing |
| `on-sale-25-days-in-all` | made off sale; on sale for 20 days, off for 20, on for 5; a 20% markdown | 9.92 | none | none | now 9.92 |
| `on-sale-30-days-in-all` | the same with 10 days on sale at the end | 9.92 | 12.40 | 20 | from 12.40 to 9.92 |
| `reduced-off-and-back` | a 20% markdown runs for 10 days; off sale for 5; back | 9.92 | 12.40 | 20 | nothing |
| `reduced-off-and-back-lower` | the same, back with a 40% markdown | 7.44 | 9.92 | 25 | from 9.92 to 7.44 |
| `reduced-off-cut-and-back` | the same, the save that takes it off sale sets the 40% | 7.44 | 9.92 | 25 | from 9.92 to 7.44 |
| `reduced-off-raised-and-back` | the same; meanwhile the markdown is removed and the price raised to 20.00 (24.80), and both are put back | 9.92 | 12.40 | 20 | nothing |
| `reduced-off-30-days` | a 20% markdown runs for 10 days; off sale for 30; back | 9.92 | none | none | nothing |
| `reduced-while-off-sale` | off sale; a 20% markdown 2 days later; back after 8 more | 9.92 | 12.40 | 20 | from 12.40 to 9.92 |
| `deleted-raised-and-restored` | deleted, price to 20.00 (24.80), 40 days later a 60% markdown, restored | 9.92 | none | none | now 9.92 |
| `sold-out-raised` | sold out, price to 20.00 (24.80); 40 days later back in stock with a 60% markdown | 9.92 | none | none | now 9.92 |
| `sold-out-raised-briefly` | the same with 10 days sold out | 9.92 | 12.40 | 20 | from 12.40 to 9.92 |
| `in-stock-25-days-in-all` | made off sale; on sale for 20 days, sold out for 20, in stock for 5; a 20% markdown | 9.92 | none | none | now 9.92 |
| `in-stock-30-days-in-all` | the same with 10 days in stock at the end | 9.92 | 12.40 | 20 | from 12.40 to 9.92 |
| `sold-out-then-reduced` | sold out; a 20% markdown 2 days later; still sold out | 9.92 | none | none | now 9.92 |
| `sold-out-reduced-and-back` | the same, back in stock after 8 more days | 9.92 | 12.40 | 20 | now 9.92 |
| `reduced-sold-out` | a 20% markdown runs for 10 days; sold out for 5, and still | 9.92 | 12.40 | 20 | nothing |
| `reduced-sold-out-and-back` | the same, back in stock | 9.92 | 12.40 | 20 | nothing |
| `reduced-sold-out-30-days` | a 20% markdown runs for 10 days; sold out for 30, and still | 9.92 | none | none | nothing |
| `reduced-sold-out-30-days-and-back` | the same, back in stock | 9.92 | none | none | nothing |
| `reduced-sold-out-cut` | a 20% markdown runs for 10 days; sold out; 40% two days later; still sold out | 7.44 | none | none | now 7.44 |
| `reduced-sold-out-cut-and-back` | the same, back in stock | 7.44 | 9.92 | 25 | now 7.44 |
| `reduced-sold-out-raised` | a 20% markdown runs for 10 days; sold out; the markdown is removed and the price set to 9.00 (11.16); still sold out | 11.16 | none | none | nothing |
| `reduced-sold-out-made-regular` | a 20% markdown runs for 10 days; sold out; the markdown is removed and the price set to 8.00 (9.92); still sold out | 9.92 | none | none | nothing |
| `reduced-sold-out-raised-and-back` | sold out as in `reduced-sold-out-raised`; both put back and back in stock | 9.92 | 12.40 | 20 | from 12.40 to 9.92 |
| `sold-out-lower-price-meanwhile` | sold out, price to 8.00 (9.92) for 10 days, back in stock at 10.00; a 20% markdown 5 days later | 9.92 | 12.40 | 20 | from 12.40 to 9.92 |
| `sold-out-order-wide-and-back` | sold out; an automatic 10% off the whole order starts 2 days later; back in stock after 3 more | 11.16 | 12.40 | 10 | nothing |
| `sold-out-then-hidden` | sold out for 20 days; off sale, price to 20.00 (24.80), restocked; 20 days later back with a 60% markdown | 9.92 | none | none | now 9.92 |

**Sold out is off sale for the record** (`Product.is_offered`): the Commission
notice (section 4.2) names "temporarily out of stock" as an interruption of the
offer, and every order needs stock. Its page stays open, though, so while it is
sold out a reduction is announced only beside the price it was offered at: one
set or changed meanwhile announces nothing until the product is back. A product
of a variant group follows its own stock. Units another shopper's checkout holds
are in stock until they are sold. This leaves out a lower price too
(`sold-out-lower-price-meanwhile`): the page showed it, but nobody was charged it,
and section 2.1 asks for the lowest price charged.

### A lower price everybody was offered

Two offers make a product cheaper without lowering the price of its page:

- **an amount given once per order** (a fixed amount off products or categories,
  or a percentage with a ceiling): one piece in a cart of its own costs less, a
  second one more;
- **a code every shopper is shown** (`promotion.managers.code.publishable_code_q`,
  with uses left): "20% off with SUMMER" is not a personal discount (Commission
  notice 2021/C 526/02, section 2.3; Code of Conduct, ΦΕΚ Β' 1140/2025, questions
  33 and 34).

The page keeps the price every cart holds to, and so do the feeds, the search and
the cart. `ProductOfferSpell` records the lower one, and **only the earlier price
of a reduction that starts later reads it**: the lowest price of the 30 days counts
it like the page's own (`evaluation.py: _offered_before`), and a price at or above
it announces nothing. An episode in force keeps the reference it was given.

What counts is `promotion.offers.OFFERS_PRICE`, live and with uses left:

| Offer | Counts | Why |
|---|---|---|
| a percentage, with or without a ceiling, on products, categories or the order | yes | a price reduction of each product (section 2.2) |
| a fixed amount off products or categories | yes | one piece bought alone costs less |
| a fixed amount off the whole order | no | what it takes off one product depends on the rest of the cart (#1384) |
| a limit per customer or in total | yes, while uses are left | everybody can get it |
| a minimum amount, or from 2 pieces | no | an offer under a condition is outside the rule (the Code, par. 58) |
| first order only | no | it picks shoppers by what they bought before (the Code, question 33) |
| a personal or a single-use code | no | it is not published |
| buy-X-get-Y, a gift, free shipping | no | a deal on a basket |

`PromotionEngine.lowest_single_unit_discount` works it out by the cart's own rules:
a cart with one piece, with the automatic promotions alone or beside one of the
codes, since a cart holds one. The lowest of them is recorded when it is below the
page's price and the product is on sale.

In each case below the product is **12.40** and was on sale for 60 days; the offer
runs for the 10 days before a 50% markdown unless the case says more, and "alone"
and "with others" are as in [`docs/promotions.md`](promotions.md). Each is a test
(`tests/integration/product/pricing/test_offered_price_table.py`, which reads the
amounts from this table).

| Case | What everybody is offered | Lowest offered | Price then | Earlier price | Percent |
|---|---|---|---|---|---|
| `amount` | 5.00 off the product | 7.40 | 6.20 | 7.40 | 16 |
| `amount-ended` | the same, ended 2 days before the markdown | 7.40 | 6.20 | 7.40 | 16 |
| `amount-long-ended` | the same, ended 31 days before it | 7.40 | 6.20 | 12.40 | 50 |
| `amount-above-the-price` | 20.00 off the product | 0.00 | 6.20 | none | none |
| `ceiling` | 50% off the product, at most 3.00 | 9.40 | 6.20 | 9.40 | 34 |
| `ceiling-not-reached` | 10% off the order, at most 3.00 | 11.16 | 6.20 | 11.16 | 44 |
| `two-alone` | 5.00 off the product alone; 3.00 off it alone | 7.40 | 6.20 | 7.40 | 16 |
| `two-together` | 3.00 off the product with others; 2.00 off it with others | 7.40 | 6.20 | 7.40 | 16 |
| `amount-beside-shown-alone` | 10% off the order alone; 2.00 off the product alone | 10.40 | 5.58 | 12.40 | 55 |
| `amount-beside-shown-together` | 10% off the order with others; 2.00 off the product with others | 9.16 | 5.58 | 12.40 | 55 |
| `amount-worth-less-than-shown` | 20% off the order alone; 1.00 off the product alone | none | 4.96 | 12.40 | 60 |
| `amount-off-the-order` | 5.00 off the order | none | 6.20 | 12.40 | 50 |
| `code` | the code 20% off the order | 9.92 | 6.20 | 9.92 | 37 |
| `code-amount` | the code 5.00 off the product | 7.40 | 6.20 | 7.40 | 16 |
| `code-beside-automatic-alone` | 10% off the order alone; the code 20% off the order alone | 9.92 | 5.58 | 12.40 | 55 |
| `code-beside-automatic-together` | the same, both with others | 8.68 | 5.58 | 12.40 | 55 |
| `code-beside-amount-together` | 1.00 off the product with others; the code 20% off the order with others | 8.92 | 6.20 | 8.92 | 30 |
| `code-worth-less-than-shown` | 20% off the order alone; the code 10% off the order alone | none | 4.96 | 12.40 | 60 |
| `two-codes` | the code 10% off the order with others; the code 20% off the order with others | 9.92 | 6.20 | 9.92 | 37 |
| `on-its-category` | the code 20% off its category | 9.92 | 6.20 | 9.92 | 37 |
| `on-a-parent-category` | 5.00 off the products of the category above its own | 7.40 | 6.20 | 7.40 | 16 |
| `left-out-of-it` | the code 20% off the order, but for the product's category | none | 6.20 | 12.40 | 50 |
| `starts-later` | the code 20% off the order, from the 5th day | 9.92 | 6.20 | 9.92 | 37 |
| `not-started` | the same, from the 30th day | none | 6.20 | 12.40 | 50 |
| `ended-by-its-date` | the same, until the 5th day | 9.92 | 6.20 | 9.92 | 37 |
| `switched-off-and-on` | 5.00 off the product, off for 3 days between | 7.40 | 6.20 | 7.40 | 16 |
| `code-withdrawn` | the code 20% off the order, switched off 31 days before the markdown | 9.92 | 6.20 | 12.40 | 50 |
| `code-used-up` | the code 20% off the order for 2 orders, used by 2 on the 3rd day | 9.92 | 6.20 | 9.92 | 37 |
| `personal-code` | the code 20% off the order, for one customer | none | 6.20 | 12.40 | 50 |
| `single-use-code` | the code 20% off the order, for one order | none | 6.20 | 12.40 | 50 |
| `minimum-amount` | the code 20% off the order, from 1.00 | none | 6.20 | 12.40 | 50 |
| `minimum-quantity` | 5.00 off the product from 2 pieces | none | 6.20 | 12.40 | 50 |
| `minimum-of-one-piece` | 5.00 off the product from 1 piece | 7.40 | 6.20 | 7.40 | 16 |
| `first-order` | the code 20% off a first order | none | 6.20 | 12.40 | 50 |
| `once-per-customer` | the code 20% off the order, once per customer | 9.92 | 6.20 | 9.92 | 37 |
| `deal-on-a-basket` | buy one, get one; free shipping | none | 6.20 | 12.40 | 50 |
| `sold-out-meanwhile` | 5.00 off the product, only while it is sold out | none | 6.20 | 12.40 | 50 |
| `off-sale-during-it` | 5.00 off the product; after 5 days it goes off sale, until the amount has ended | 7.40 | 6.20 | 7.40 | 16 |
| `vat-rate-changed` | the code 20% off the order; after 5 days the 24% rate itself becomes 14% | 9.12 | 5.70 | 9.12 | 37 |
| `wholesale` | a wholesale price of 3.00 | none | 6.20 | 12.40 | 50 |
| `another-variant` | 5.00 off another variant of it | none | 6.20 | 12.40 | 50 |
| `free-product` | its price becomes 0.00; the code 20% off the order | none | 0.00 | none | none |
| `already-reduced` | a 20% markdown; after 5 days the code 20% off the order | 7.94 | 6.20 | 12.40 | 50 |
| `reduced-while-it-runs` | the code 20% off the order; a 10% markdown the day before the one of 50% | 8.93 | 6.20 | 8.93 | 30 |
| `code-made-automatic` | the code 20% off the order is made automatic, and ended, on the day of the markdown | 9.92 | 6.20 | 9.92 | 37 |

A code made automatic (`code-made-automatic`) announces nothing on the day it
moves into the page's price: everybody could pay that price the day before.

## Every path that moves a price

| Path | How it records | Source |
|---|---|---|
| `Product.save()` touching price, markdown, VAT or category (a promotion can cover it), taking the product on or off sale, or selling it out or restocking it | plans before the save so the derived columns ride the same UPDATE, writes the spells after it; locks the product's row as it reads it, a moment before its own UPDATE would | `src/product/models/product.py`, `src/product/pricing/service.py: plan_for_save, record_spells` |
| The admin's "Apply custom discount" and "Clear discount" bulk actions | save each product in pk order (never `update()`), so the save path above runs for every row | `src/product/services.py: ProductService.set_discount, clear_discount` |
| A catalogue import (`docs/catalogue-files.md`) | saves each product it changes, one transaction each, so the save path above runs for every row | `src/product/catalogue/changes.py: save_changes`, `create_product` |
| The undo of a catalogue import | gives each product its price from before through the same save, as a new price from now on: the days of the import's price stay in the records. It sends no message (`product.news.untold`) | `src/product/catalogue/undoing.py: take_back` |
| A sale, a return, an order edit, an import and its undo, an AI app | each ends in a `Product.save()` of `stock` under the product's row lock, so the save path above runs: it reads the stored stock in the one query a sale makes for it (`src/product/availability.py`) and writes a record only when the stock reaches zero or leaves it, in the transaction of the stock | `src/order/inventory/stock.py`, `src/order/inventory/reservations.py`, `src/product/pricing/service.py: crosses_zero` |
| The demo store's nightly reset, the one writer of stock through `update()` | re-records the products it restocks | `src/devtools/demo_account/reset.py: _refresh_restocked` |
| A `Vat` rate edit | task re-prices the rate's products in batches, then reindexes them | `src/product/signals.py`, `src/product/tasks.py: sync_price_records` |
| An unconditional automatic promotion starting, ending or being edited, or a usage limit reached | the offer queue's drain task re-records the products in its scope before reindexing them | `src/promotion/offer_sync.py: refresh_products`, `src/promotion/signals.py` |
| A promotion window opening or closing | the 5-minute window sweep | `src/promotion/offer_sync.py: refresh_window_changes` |
| A change to a promotion on the whole order (saved, deleted, moved to products or categories, its window or its total limit passing) | the same two tasks re-record **every** product, a batch at a time, and reindex the ones whose price moved | `src/promotion/offer_sync.py: refresh_catalogue` |
| The nightly reconciliation | the same pass over every product, writes only what differs | `src/product/tasks.py: reevaluate_price_episodes` |

A price field, `active` or `stock` must never be changed with
`queryset.update()` alone: it skips all of the above. The nightly sweep exists for what no
path can see, such as a promotion that was already running when the records
were first written. Switching promotions off or on (the store's
`PROMOTIONS_ENABLED`, the plan's `promotions_enabled`) runs the same sweep for
that store at once (`src/promotion/signals.py`). A promotion's start is
recorded when the queue or sweep notices it (seconds to five minutes), not at
its `starts_at`.

Those price columns move through `bulk_update`, which sends no `post_save`,
so `sync_product_prices` queues the `products` cache-surface purge itself
(`core.cache.invalidation.mark_surface_stale`) when it changed anything: a VAT
edit, a promotion window and the nightly sweep reach the storefront without
waiting for the cache TTL. A promotion window passing
(`promotion.offer_sync.refresh_window_changes`) and the admin's coupon-code
generator do the same for the `promotions` surface. Reviews, blog comments and
promotion codes are on their surfaces' `invalidated_by`, and the bulk
moderation actions save row by row, so approving, rejecting or hiding one
shows at once.

## The price in the admin

`Product.price` is without VAT and its label says so ("Price without VAT", in the
form, the list's filter and the history). Beside it the product's page shows what
the customer pays, `product.pricing.service.price_paid` for the values in the
boxes: `src/product/admin/customer_price.py` answers the page each time the price,
the VAT, the discount or the category changes, and the page does no arithmetic of
its own. It says the VAT rate, whether a discount or a promotion is taken off, and,
in a store with wholesale prices, that approved wholesale customers pay the price of their group.
Until the price and the VAT are filled in, or while they hold what a save refuses
(`Product.clean`: a negative price, a discount outside 0 to 100), it says that
instead of a figure. The product list shows the recorded `effective_price`, with the price without VAT in
small letters under it.

## Messages about a lower price

The favourites notification, the price-drop email and the target a price alert
waits for name one price: `effective_price`, what a customer pays, promotions
included. Nothing on the way computes a price again.

**Shoppers are told of the merchant's lower price, never of a promotion that
starts or ends**, and only of a product they can open. `Product.save` decides
it (`src/product/pricing/service.py`, `src/product/news.py`):

- **On sale:** the product's price before and after the save, both under the
  promotions running now. A promotion whose start or end the price records
  have not caught up with (up to five minutes) is on both sides, so it neither
  causes a message nor hides one.
- **Back on sale:** the save that takes a product off sale keeps what shoppers
  saw last: the price they paid (`off_sale_price`), the product's own price
  without promotions (`off_sale_own_price`) and its stock (`off_sale_stock`).
  The save that returns it tells of a lower price only when both prices are
  lower than those, and of a restock only when it was sold out then. The three
  columns are empty while a product is on sale, and for one never on sale. A
  deletion takes a product off sale and a restore puts it back, so they do the
  same, in bulk too.

- **Never of a mistake put right:** what is saved under `product.news.untold` (the undo of
  an import) tells nobody.

Every case below is a test
(`tests/integration/product/pricing/test_price_message_table.py`, which reads
the names from this table). VAT is 24%; the product starts on sale at 10.00
before VAT, **12.40** to the customer; "half off" is an automatic promotion of
50% on it. A product is off sale when it is not active or is deleted.

| Case | What happens | Customers are told |
|---|---|---|
| `cut` | price to 8.00 | 9.92 |
| `rise` | price to 11.00 | nothing |
| `promotion-starts` | half off starts, recorded | nothing |
| `promotion-starts-then-other-save` | half off starts by date, then the SKU is saved before the records catch up | nothing |
| `promotion-starts-then-rise` | half off starts by date, then price to 11.00 before they catch up (6.82) | nothing |
| `promotion-ends-then-other-save` | half off ends by date, then the SKU is saved before they catch up | nothing |
| `promotion-ends-then-cut` | half off ends by date, then price to 8.00 before they catch up | 9.92 |
| `cut-under-promotion` | half off runs, price to 8.00 | 4.96, with the offer |
| `back-unchanged` | off sale, back | nothing |
| `back-after-cut` | off sale, price to 8.00, back | 9.92 |
| `back-hiding-save-cuts` | one save takes it off sale and sets 8.00; back | 9.92 |
| `back-returning-save-cuts` | off sale; one save sets 8.00 and puts it back | 9.92 |
| `back-hiding-save-raises` | one save takes it off sale and sets 11.00; then 9.00; back | 11.16 |
| `back-after-rise` | off sale, price to 11.00, back | nothing |
| `back-promotion-all-along-rise` | half off runs (6.20); one save takes it off sale and sets 11.00; back at 6.82 | nothing |
| `back-promotion-all-along-cut` | half off runs (6.20); off sale, price to 8.00, back | 4.96, with the offer |
| `back-promotion-started` | off sale, half off starts, back at 6.20 | nothing |
| `back-promotion-started-and-cut` | off sale, half off starts, price to 8.00, back | 4.96, with the offer |
| `back-promotion-ended` | half off runs (6.20); off sale, it ends, back at 12.40 | nothing |
| `back-promotion-ended-and-cut` | half off runs (6.20); off sale, it ends, price to 8.00, back at 9.92 | nothing |
| `back-promotion-ended-and-deep-cut` | half off runs (6.20); off sale, it ends, price to 4.00, back | 4.96 |
| `back-vat-rate-edited` | off sale, the 24% rate itself becomes 13%, back | 11.30 |
| `back-deleted-and-restored` | deleted, price to 8.00, restored | 9.92 |
| `back-without-history` | no history row is left; off sale, price to 8.00, back | 9.92 |
| `back-twice` | off sale, price to 8.00, back; off sale and back again | 9.92, once |
| `back-restocked` | sold out; off sale, stock to 4, back | back in stock |
| `back-restocked-in-stock-before` | in stock; off sale, stock to 0, then to 4, back | nothing |
| `back-returning-save-restocks` | sold out; off sale; one save sets stock 4 and puts it back | back in stock, once |
| `back-returning-save-restocks-in-stock-before` | in stock; off sale, stock to 0; one save sets 4 and puts it back | nothing |
| `never-on-sale` | made off sale, price to 8.00, stock 0 to 4, on sale | nothing |

**A price that includes a promotion says so.** The merchant's own lower price
stays; a promotion ends. When the price named is below the product's own, the
message adds that it includes an offer that runs now and can end.

**The old price in a message is `prior_price`, or none.** A message that
announces a reduction states the prior price, the lowest of the 30 days before
it (Directive 98/6/EC, art. 6a), never the price that was replaced.
`Product.announced_prior_price` is the one rule: `prior_price`, when a whole
percent may be announced. The favourites notification then says "dropped from
... to ...", and the alert email names it as the lowest price of the 30 days
before the reduction. Without one (a lower net price, a product offered for
under 30 days, a price above the lowest of those days), both name the new
price alone and do not call it a drop. The alert email's subject never does.
The newsletter's product cards follow the same property. Both tasks read it
from the product when they run, and leave it out if the price has changed
again since the save.

Only a product save sends a message. A promotion that starts, an edit of a
`Vat` rate and the nightly sweep record the new price through
`sync_product_prices` and message nobody; a lower rate edited while a product
is off sale is told when it returns, since that price stays.

## The price per unit

The price of a kilogram, a litre or a metre beside every price above, the earlier
one included, is worked out from it: [`price-per-unit.md`](price-per-unit.md).

## Records are kept

Spells are legal records. `clean_old_history` only touches simple-history
tables, and nothing deletes a spell. A price the product had while it was off
sale stays on record too, marked `on_sale = false`; the admin's price record
shows it, and the public price history leaves it out (a gap between two
spells).

## The backfill

`product` migration `0050_backfill_price_spells` replays `HistoricalProduct`
(at most 365 days) through the same evaluation function, per schema, so a
product whose markdown started before the records existed has its reference
immediately when its history still shows the earlier price. It is idempotent (a product with spells is skipped) and loads no
live model code. What it cannot know:

- prices older than the oldest surviving history row: a product with no
  history gets one spell from `created_at`, and any long-running markdown on
  it announces nothing;
- the VAT rate of each historical row (history keeps the VAT id): the current
  rate is applied;
- automatic promotions (`Promotion` has no history): one already running is
  picked up by the next nightly sweep, with its start recorded then.

A release that changes which promotions a price counts records every product's
price again by itself: its migration (`tenant.migration_helpers.queue_price_run`,
used by `promotion` `0010_price_run` and `0011_price_run`) leaves one
`reevaluate_price_episodes` per store in `DeferredDispatch`, due 15 minutes later.

`product` `0091_spells_off_sale` marks the time off sale in the spells written
before they recorded it (0090 adds the column): it cuts a spell where
`HistoricalProduct` says the product went on or off sale, so the parts cover
the spell they came from, and replays a reduction such a product announces
through `evaluate_reduction`. The time before the oldest history row takes the
state of that row, and with no row left the state the product has today, so a
price nobody may have been offered is not named. It locks the products in pk
order until it commits. For the products whose announcement it corrects it
leaves one `sync_price_records` in `DeferredDispatch`
([`docs/deferred-dispatch.md`](deferred-dispatch.md)), due 15 minutes later:
the release then serving reindexes them and purges their pages.
`0094_spells_sold_out` does the same with the time sold out, from the `stock`
every history row holds, and also leaves a price run: the release still serving
records no sell-out. Both are `src/product/migration_helpers.py:
mark_time_off_sale`. The history keeps a year. What is older takes the state of
the oldest row left, as above: a product whose oldest row has no stock has its
whole earlier record marked as not offered. A spell already marked off sale
stays so.

## API

| Field | Where | Meaning |
|---|---|---|
| `priorPrice` | `ProductSerializer`, search hits, Meilisearch `prior_price` | the reference, null when nothing may be announced |
| `reductionStartedAt` | `ProductSerializer`, `ProductVariantSerializer`, `AgentFavouriteSerializer` (one field, `AnnouncedReductionStartField`, in `EffectivePriceFieldsSerializer`) | when the reduction in force began; null exactly when `priorPrice` is, because `Product.reduction_started_at` is also set for a reduction that announces nothing. Not in search hits: they are index documents, and the field would need a Meilisearch attribute and a reindex |
| `effectivePrice` | `ProductSerializer`, search hits | what the customer pays now, promotions included |
| `announcedDiscountPercent` | `ProductSerializer`, search hits, Meilisearch `announced_discount_percent` | integer percent from `priorPrice` to `effectivePrice`, null with no announcement |
| `effectivePrice`, `priorPrice`, `announcedDiscountPercent` | `AgentFavouriteSerializer` (`/api/v1/agent/me/favourites`) | the same three fields, one definition (`EffectivePriceFieldsSerializer`) shared with `ProductSerializer`; the row's `finalPrice` is **deprecated** there (`deprecate_fields` in the OpenAPI schema), in favour of `effectivePrice` |
| `effectivePrice`, `priorPrice`, `announcedDiscountPercent` | `ProductVariantSerializer` (`/api/v1/product/{id}/variants`) | each sibling's own three fields, the same `EffectivePriceFieldsSerializer`, so a variant swatch or an agent's variant list shows the price and announcement its product card shows |
| `pricePerUnit` | `ProductSerializer`, `ProductCardSerializer`, `ProductVariantSerializer`, `AgentFavouriteSerializer` (shared through `EffectivePriceFieldsSerializer`) and search hits | `amount`, `priorAmount` (null when `priorPrice` is), `per` and the pack's `quantity` and `unit`. Search hits read it from the product's row. On every response the field is optional in the schema so a storefront can adopt it in any order, and null without a net quantity |
| `pricePerUnit` | `CartItemSerializer`, `StaffProductSerializer`, `B2BPriceSerializer` and `QuoteLineSerializer` | From `finalPrice` or, on a quote line, `unitPrice`. This includes the shopper's wholesale price where applicable. `priorAmount` is null |
| `pricePerUnit` | `QuoteCheckoutOfferSerializer` | `amount` from `offerPrice` and `priorAmount` from the standalone `price` |
| `?minAnnouncedDiscountPercent=` / `?ordering=-announcedDiscountPercent` | `ProductFilter`, `ProductViewSet.ordering_fields` | list filter and sort on the same percent (`with_announced_discount_percent()`); the discounted rail uses both |
| `?onOffer=` | `ProductFilter` | products with a markdown, or covered by a live automatic promotion on products or categories (`with_offer_kind()`); the discounted rail adds it, so that an order-wide percentage does not fill it with the whole catalogue |
| `?minEffectivePrice=` / `?maxEffectivePrice=` / `?ordering=effectivePrice` | `ProductFilter`, `ProductViewSet.ordering_fields` | list price filter and sort on `effective_price`, a stored column |
| search `price_min` / `price_max` / `sort=effectivePrice` / `facets=effective_price` | `src/search/views/product.py`, Meilisearch `effective_price` (filterable, sortable, displayed) | price filter, sort and the price-range slider stats on the same price |

Price filter and price sort follow what the customer pays, not the list
price: a product under a 20% automatic category promotion is found by a price
filter at its promoted price and sorts there, while a conditional promotion
(minimum quantity or subtotal, first order, per-customer limit) changes neither,
because the cart only honours it for a basket that meets the condition. B2B
group prices are not in the index or the filter either.

The price before promotions (`finalPrice`) is a field of the product and of
every search hit: the cart and orders read it, and the storefront's product card
falls back to it for a hit whose `effectivePrice` is not recorded yet. It has no
filter, facet or sort surface: price filters, the price-range facet and price
sorts all use the effective price (`price_min` / `price_max` compare with
`effective_price`; expand/contract for API contracts, `docs/migrations.md`). An
unknown `facets` or `sort` value is ignored by the search view, so a client
asking for `final_price` gets no stats, or the default order, rather than an
error. The Meilisearch `final_price` document field and displayed attribute
stay for as long as a hit's `finalPrice` is read.

**Known recording lag.** The price is recorded when the offer queue or the
5-minute window sweep notices a promotion, then the product is reindexed, so a
promotion's effect on filter, sort and index lands within about five minutes of
its `starts_at` / `ends_at` (seconds for an edit, through the queue). In that
window the listing, the filter and the cart can disagree. A product whose
`effective_price` is not recorded yet (null) is absent from the price filter
and sorts last until the nightly reconciliation fills it.

`GET /api/v1/product/{id}/price-history` serves the spells the product was on
sale, oldest first.

Every price field above reads a stored column, so a list costs no query per row.
`discountPercent`, `discountValue` and `priceSavePercent` are the merchant's
markdown, not an announcement, so they are not in the product and search-hit
payloads (nor `discount_percent` in the Meilisearch displayed attributes): a
client that strikes a price through must use the fields above. The merchant's
input is `Product.discount_percent` (the admin form, the product write API, the
`minDiscountPercent` / `maxDiscountPercent` filters, the `discountPercent`
ordering, and the indexed `discount_percent` that the
`stock:desc, discount_percent:desc` ranking rule and the on-offer flag use).

The deploy's PreSync hook applies the new displayed, filterable and sortable fields
(`prior_price`, `announced_discount_percent`, `effective_price`) with
`meilisearch_apply_settings --all-tenants`. Documents indexed before such a
field existed only gain it when they are rebuilt, so a release that adds one
is followed by
`manage.py meilisearch_sync_index product.ProductTranslation --all-tenants`;
without `--all-tenants` the command runs in the public schema, which holds no
products. Taking an attribute out of the filterable list needs only the settings step:
the documents keep the field, so no reindex.

## The demo store's price history

The demo catalogue is seeded already marked down, so left alone its products
have no full-price spell older than 30 days and the rule above announces
nothing. The `price-history` step of `manage.py seed_demo_store`
(`src/devtools/demo_price_history.py`) therefore records, for every marked-down
demo product, a full-price spell that began before the look-back window and
ends where the reduction starts, a fixed point inside the 60-day progressive
window. Only that full-price spell is written by the seed; the reduction's
spell and `effective_price` / `prior_price` / `reduction_started_at` come from
`sync_product_prices`, the same path the app uses. It is demo-only because it
deletes and back-dates spells, which the platform never does: it touches only
the seed's own `demo-` products. Re-running changes nothing while a product's
history is already what the seed writes.

The nightly demo reset (`src/devtools/demo_account/reset.py: reset_demo_account`) runs
the same step, so a history that a price change broke, or one that was never
seeded, is repaired by the next night, and the store's caches are purged when
anything was rebuilt. To repair one at once, run
`manage.py seed_demo_store --schema demo --only price-history` followed by
`manage.py seed_demo_store --schema demo --only cache-purge`.

## The markdown formula

The markdown reduces the NET price and VAT is charged on what is left:
`final_price = price * (1 - p) * (1 + vat)`, so a 10% markdown takes 10% off
what the shopper pays (30.00 net at 24% VAT: 37.20 list, 33.48 with 10% off).
`Product.discount_value` is the markdown on the net price, `Product.vat_value`
is the VAT of the price actually charged, and
`final_price == price - discount_value + vat_value`. The SQL twins in
`src/product/managers/product.py` follow the same definition. Spells keep the
prices customers were actually charged: `0051_reprice_discounted_products`
recorded the move to this formula as an ordinary price drop (the spell closed, a
new one opened at the new price, the episode re-evaluated by
`evaluate_reduction`). A product whose current spell did not hold the old
formula's price carries a promotion; the migration left it to the nightly
sweep, which re-prices it the same way.

## A product always has a VAT rate

A product without a rate is priced, indexed, snapshotted onto its order lines
and invoiced at 0%: a wrong Greek invoice. So `Product.vat` is required on every
write path and its rate cannot be deleted:

- **Deleting a `Vat` row in use is refused** (`on_delete=PROTECT`): the model
  raises `ProtectedError`, and the admin's delete page and its "delete
  selected" action list the products and offer no confirm button. Move the
  products to another rate first. There is no API that deletes a rate.
- **Both product serializers require `vat`** (`ProductSerializer` and
  `ProductWriteSerializer`; a PATCH may leave it out, never clear it) and the
  admin form requires it (`blank=False`). The schema's `vat` is required on
  write and not nullable on read.
- **The standard rate** is `vat.constants.STANDARD_VAT_RATE` (24%, myDATA
  category 1): a `Vat` row has only a `value`, so the value is what names the
  standard row. The demo-store seed uses it and refuses to run without it;
  `vat` 0007 seeds the row for every store.
- **`product` 0068 backfills** every product without a rate to the standard
  row, per store schema, and fails (naming the schema) when a store has such
  products and no standard row. The products' gross price rises by the rate;
  the rows are updated in place, so the price records and search documents
  catch up in the nightly `reevaluate_price_episodes` sweep.
- **`Product.vat` is NOT NULL in the database** (`product` 0070, the contract
  step of 0069: `contract_of = [("product", "0069_product_vat_required")]`). It
  REFUSES to run while any product in the schema (soft-deleted ones included)
  holds a NULL, with an error naming the schema and the count, before it
  alters anything; it never fills or guesses a rate. So `Product.vat_percent`
  is `self.vat.value`, `with_vat_value_annotation` has no NULL case, and
  `mydata_readiness` does not count NULLs: no code path handles a product
  without a rate, because none can exist.
- **`Vat.value` is unique** (`vat` 0010, `vat_value_unique`). A store holding
  two rows of one rate makes the migration abort with an `IntegrityError`
  naming the duplicated values and the schema, before anything is built: which
  row stays is a person's call (move the products of one to the other in the
  admin, delete the empty row, migrate again). The Vat admin form shows a
  repeated rate as a form error. This is what makes "the standard row" a
  lookup (`Vat.objects.get(value=STANDARD_VAT_RATE)` in the demo-store seed)
  instead of a guess.
