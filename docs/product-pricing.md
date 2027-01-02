# Product pricing: the EU Omnibus prior price

A reduction a customer is shown (a struck-through "was" price, a "-N%" badge, an "offer" label) states the
**prior price**: the lowest price the product was offered at in the 30 days on sale before the reduction
began. Read this before you touch `Product.save`, `final_price`, VAT rates or what a promotion does to a listed
price.

Related pages: the lower price everybody was offered ([offered-prices.md](offered-prices.md)), the price per
unit ([price-per-unit.md](price-per-unit.md)), and what several promotions take off a cart
([promotions.md](promotions.md)).

| File | What it does |
|---|---|
| `src/product/pricing/evaluation.py` | `evaluate_reduction`, the whole rule as one pure function |
| `src/product/pricing/service.py` | The only writer of the price records and the stored price columns |
| `src/product/pricing/constants.py` | The statutory 30 and 60 days (not deployment settings) |
| `src/product/models/price_spell.py`, `offer_spell.py` | The records |
| `src/product/news.py` | Which changes send a message |
| `src/promotion/offer_sync.py` | Re-records products when a promotion changes |

## The rule

It is the strictest common denominator of Greece (art. 9ι of Law 2251/1994) and Cyprus (art. 45 of Law
112(I)/2021), so there is no per-country switch.

- The reference is fixed when the reduction starts, never rolling.
- The announced percentage is computed from that prior price (CJEU C-330/23), never from the list price.
- **A price counts only while the product was on sale** (in stock, active and not deleted): nobody was offered
  the others. Time off sale does not count towards the 30 days either, so they reach back over it to 30 days
  on sale (Commission notice 2021/C 526/02, section 4.2).
- The 30 days count from the start of their first day in the store's time zone (`TIME_ZONE`), so a price that
  ended that morning counts. A lower earlier price is always allowed (section 2.1).
- A product on sale for less than 30 days in all announces nothing. Neither does one not on sale at any moment
  of the 30 days before the reduction, because the page, emails and feeds call the reference "the lowest
  price in the 30 days before the reduction".
- A reduction starts when shoppers can buy at it, never while the product is off sale.
- Progressive, uninterrupted reductions keep the first reference, only within 60 days of it. Any price
  increase breaks the chain.
- A reduction that stops, even for a day, ends the episode. The next one is new, with a new reference.
- Less than 30 days off sale does not end a reduction whose price is the same on return. A lower price then is
  a new reduction, because the progressive rule holds only without interruptions.
- There is no exemption for perishables. The granularity is the `Product`: siblings of a `ProductVariantGroup`
  each have their own price.

B2B wholesale prices are outside consumer law and are not recorded.

## What is recorded

| What | Where |
|---|---|
| `ProductPriceSpell`: a period during which the consumer **gross** unit price was constant and shoppers could buy the product, or could not (`on_sale`). `valid_to` null is current. Append-only; the only change is closing the current spell | `src/product/models/price_spell.py` |
| `ProductOfferSpell`: a period during which everybody could buy one piece below the page's price, while on sale ([offered-prices.md](offered-prices.md)). No row means nothing lower was offered | `src/product/models/offer_spell.py` |
| `Product.effective_price`: what a customer pays now, gross | Stored column |
| `Product.prior_price`: the frozen reference, null when nothing may be announced | Stored column |
| `Product.reduction_started_at`: when the reduction in force began. Set with a null `prior_price`, it means "reduced, but nothing may be announced" | Stored column |

The recorded price is `Product.final_price` (price plus VAT minus the markdown) minus what the
**unconditional automatic promotions** take off one unit. The three columns are derived:
`HistoricalRecords` excludes them, and only `src/product/pricing/service.py` writes them.

### Which promotions lower it

Only a promotion that needs nothing from the basket (`promotion.offers.REDUCES_PRICE`): automatic, a
percentage off products, categories or the whole order, without a ceiling, a minimum quantity or subtotal, a
first-order rule or a per-customer limit. Every cart takes at least that off each unit, so the page never
shows less than a cart charges ([promotions.md](promotions.md)). The amount is computed by the cart's own
rules over a one-line cart (`PromotionEngine.single_unit_discount`), so listing and cart agree to the cent.

| Promotion | Lowers the recorded price |
|---|---|
| Unconditional percentage | Yes |
| Fixed amount, or percentage with a ceiling | No: given once per order, so a second unit would cost more |
| A code | No: only who types it gets it |
| Conditional, buy-X-get-Y, gift, free shipping | No: a deal on a basket, not a price |

A fixed amount, a ceiling and a code everybody is shown can still be a price everybody was offered, which a
later reduction counts, and the offer's row on the product page shows what it costs with such a code
([offered-prices.md](offered-prices.md)).

- "10% off everything" is a general announcement, and the earlier price is then due beside each product's
  price (section 2.2).
- An order-wide promotion does not put every product "on offer": the `onOffer` filter, the discounted rail and
  the badge (`offer_kind`) stay with markdowns and promotions on products or categories.
- The offers of a product (`GET /api/v1/promotion/product/{id}`) leave out those its price already holds
  (`promotion.product_offers`), so none reads as a second discount. The Code of Conduct (ΦΕΚ Β' 1140/2025, par.
  38) bars saying that a discount is already in the price.

## How a reduction is decided

`evaluate_reduction(spells, offers, is_reduction, episode, now)` returns the episode in force, or `None`.

- `is_reduction` is a markdown (`discount_percent > 0`) or an unconditional promotion lowering the price.
- A new episode starts at `now` if the product is on sale. The reference is the minimum price of the on-sale
  spells counted back until they hold 30 days, to the start of that day, and of the offers then. There is
  none if they never hold 30 days, or the latest ended 30 days before the start or earlier. There is no
  episode if the price is not below that minimum.
- An episode holds while every change of the price **shoppers saw** since its start was a drop, each within 60
  days of the start and not after time off sale or after a lower offer ended, the product was never off sale
  for 30 days, and the price stays below the reference. Otherwise it ends and a new one is anchored. What
  the price does off sale changes nothing: the price it returns at decides.
- `announced_discount_percent(prior, current)` is the floor of the drop.

### The cases

Every surface reads the same stored columns, so each case has one answer. Each is a test
(`tests/integration/product/pricing/test_earlier_price_table.py`, which reads the amounts from this table).
VAT is 24%. The product costs 10.00 before VAT, **12.40** to the customer, and was on sale for 60 days before
the case; "made off sale" means it spent them off sale. "Order-wide" is an automatic 10% off the whole order.
The last column is the favourites notification the case ends with; a promotion sends none.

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

**Sold out is off sale for the record** (`Product.is_offered`), because the Commission notice (section 4.2)
names "temporarily out of stock" as an interruption of the offer, and every order needs stock.

- Its page stays open, so while sold out a reduction is announced only beside the price it was offered at. One
  set or changed meanwhile announces nothing until the product is back.
- A product of a variant group follows its own stock. Units held by another shopper's checkout are in stock
  until sold.
- This also leaves out a lower price (`sold-out-lower-price-meanwhile`): the page showed it but nobody was
  charged it, and section 2.1 asks for the lowest price charged.

## Every path that moves a price

| Path | How it records | Source |
|---|---|---|
| `Product.save()` of price, markdown, VAT or category, of taking on or off sale, selling out or restocking | Plans before the save so the derived columns ride the same `UPDATE`, writes the spells after it; locks the product's row as it reads it | `src/product/models/product.py`, `pricing/service.py: plan_for_save, record_spells` |
| Admin "Apply custom discount" and "Clear discount" | Saves each product in pk order, never `update()` | `src/product/services.py: ProductService.set_discount, clear_discount` |
| A catalogue import ([catalogue-files.md](catalogue-files.md)) | Saves each changed product, one transaction each | `product/catalogue/changes.py: save_changes, create_product` |
| Undo of an import | Restores the price through the same save, as a new price from now; the import's days stay on record. Sends no message (`product.news.untold`) | `product/catalogue/undoing.py: take_back` |
| A sale, return, order edit, import, undo or AI app changing stock | A `Product.save()` of `stock` under the row lock; writes a record only when stock reaches zero or leaves it | `src/order/inventory/stock.py`, `reservations.py`, `pricing/service.py: crosses_zero`, `src/product/availability.py` |
| The demo store's nightly reset, the one writer of stock through `update()` | Re-records what it restocks | `src/devtools/demo_account/reset.py: _refresh_restocked` |
| A `Vat` rate edit | A task re-prices the rate's products in batches, then reindexes | `src/product/signals.py`, `product/tasks.py: sync_price_records` |
| A code everybody may be shown, published or withdrawn (saved, deleted, generated in bulk, or its uses at the limit or below again), first or last one of its promotion only | The offer queue; only products whose page moved are reindexed | `src/promotion/signals.py: reprice_on_code_save`, `offer_sync.py: queue_code_refresh` |
| A promotion starting, ending or edited, or a usage limit reached | The offer queue's drain task re-records its products, then reindexes | `offer_sync.py: refresh_products` |
| A promotion window opening or closing | The 5-minute window sweep | `offer_sync.py: refresh_window_changes` |
| A promotion on the whole order changed, deleted, moved to products or categories, or its window or limit passing | A run re-records **every** product a slice at a time and reindexes those whose price moved; one run at a time per store | `offer_sync.py: request_catalogue_run` |
| A category moved or deleted, when a promotion names or leaves out a category | The same queue, for its branch | `src/promotion/signals.py: refresh_moved_category, refresh_deleted_category` |
| The nightly reconciliation | The same run, writes only what differs | `product/tasks.py: reevaluate_price_episodes` |

- **Never change a price field, `active` or `stock` with `queryset.update()` alone:** it skips all of the above.
  The nightly sweep only catches what no path can see.
- Switching promotions off or on (`PROMOTIONS_ENABLED`, the plan's `promotions_enabled`) runs the same sweep for
  the store at once (`src/promotion/signals.py`).
- A promotion's start is recorded when the queue or sweep notices it (seconds to five minutes), not at
  `starts_at`.
- A release that changes which promotions a price counts must record every price again. Its migration calls
  `tenant.migration_helpers.queue_price_run`.

The derived columns move through `bulk_update`, which sends no `post_save`, so `sync_product_prices` queues the
`products` cache purge itself (`core.cache.invalidation.mark_surface_stale`). The window sweep and the admin's
coupon-code generator do the same for the `promotions` surface. Reviews, blog comments and promotion codes
are on their surfaces' `invalidated_by`, and the bulk moderation actions save row by row, so approving,
rejecting or hiding one shows at once.

## Messages about a lower price

The favourites notification, the price-drop email and a price alert's target name one price:
`effective_price`. Nothing on the way computes a price again.

**Shoppers are told of the merchant's lower price, never of a promotion starting or ending**, and only of a
product they can open. `Product.save` decides it (`pricing/service.py`, `src/product/news.py`):

- **On sale:** the price before and after the save, both under the promotions running now. A promotion whose
  start or end the records have not caught up with is on both sides.
- **Back on sale:** the save that takes a product off sale keeps the price shoppers paid (`off_sale_price`),
  the price without promotions (`off_sale_own_price`) and the stock (`off_sale_stock`). The save that returns
  it tells of a lower price only when both prices are lower, and of a restock only when it was sold out. The
  columns are empty while on sale, and for a product never on sale. Delete and restore count as off and on
  sale, in bulk too.
- **Never of a mistake put right:** what is saved under `product.news.untold` tells nobody.

Each case below is a test (`tests/integration/product/pricing/test_price_message_table.py`, which reads the
names from this table). VAT is 24%; the product starts on sale at 10.00 before VAT, **12.40** to the
customer; "half off" is an automatic 50% on it. Off sale means not active, or deleted.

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

**A message whose price includes a promotion says so.** When the price named is below the product's own, the
message adds that it includes an offer that runs now and can end.

**The old price in a message is `prior_price`, or none** (Directive 98/6/EC, art. 6a), never the price that
was replaced. `Product.announced_prior_price` is the one rule: `prior_price`, when a whole percent may be
announced.

- With it, the favourites notification says "dropped from ... to ..." and the alert email names it as the
  lowest price of the 30 days before the reduction.
- Without it (a lower net price, under 30 days offered, a price above the lowest of those days), both name the
  new price alone and do not call it a drop. The alert email's subject never does.
- The newsletter's product cards follow the same property. Both tasks read it when they run, and leave it out
  if the price changed again since the save.

Only a product save sends a message. A starting promotion, a VAT rate edit and the nightly sweep record the
new price and tell nobody. A lower rate edited while a product is off sale is told when it returns.

## Records are kept

Price records are legal records. `clean_old_history` only touches simple-history tables, and nothing deletes a
spell. A price held while off sale stays on record with `on_sale = false`: the admin's price record shows it
and the public price history leaves it out. Lower offered prices have their own tab on the product's admin
page, and are not in the public history. Records older than the migrations that created them were replayed
from `HistoricalProduct`, which keeps a year.

`GET /api/v1/product/{id}/price-history` serves the on-sale spells, oldest first.

## The price in the admin

`Product.price` is without VAT, and its label says so ("Price without VAT"). Beside it the product's page shows
what the customer pays (`pricing.service.price_paid`): `src/product/admin/customer_price.py` answers each time the
price, VAT, discount or category changes, and the page does no arithmetic. It names the VAT rate, whether a
discount or promotion is taken off, and, in a store with wholesale prices, that approved wholesale customers
pay their group's price. While a value is missing or one a save refuses (`Product.clean`: a negative price, or a
discount outside 0 to 100), it says so instead.
The product list shows `effective_price`, with the price without VAT under it.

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

- Price filter and sort follow what the customer pays. A 20% automatic category promotion is found and sorted
  at the promoted price, and a conditional promotion changes neither. B2B group prices are in neither.
- `finalPrice` (before promotions) is on the product and every search hit: the cart and orders read it, and the
  storefront's card falls back to it while `effectivePrice` is not recorded. It has no filter, facet or sort. An
  unknown `facets` or `sort` value is ignored, so a client asking for `final_price` gets no stats rather than an
  error. The Meilisearch `final_price` field stays while a hit's `finalPrice` is read.
- **Recording lag:** a promotion reaches filter, sort and index within about five minutes of `starts_at` or
  `ends_at` (seconds for an edit). Meanwhile the listing, filter and cart can disagree. A product whose
  `effective_price` is null is absent from the price filter and sorts last until the nightly run fills it.
- Every price field reads a stored column, so a list costs no query per row.
- `discountPercent`, `discountValue` and `priceSavePercent` are the merchant's markdown, not an announcement, so
  they are not in product or search-hit payloads. A client that strikes a price through uses the fields
  above. The merchant's input is `Product.discount_percent`: the admin form, the write API, the
  `minDiscountPercent` and `maxDiscountPercent` filters, the `discountPercent` ordering, and the indexed
  `discount_percent` of the `discount_percent:desc` ranking rule and the on-offer flag.
- A release that adds a document field is followed by a reindex
  ([management commands](search/management-commands.md)).

## The markdown formula

The markdown reduces the NET price, and VAT is charged on what is left:
`final_price = price * (1 - p) * (1 + vat)`, so a 10% markdown takes 10% off what the shopper pays (30.00 net at
24%: 37.20 list, 33.48 with 10% off). `Product.discount_value` is the markdown on the net price,
`Product.vat_value` is the VAT of the price charged, and `final_price == price - discount_value + vat_value`.
`src/product/managers/product.py` has the SQL twins.

## A product always has a VAT rate

A product without a rate would be priced, indexed, copied onto order lines and invoiced at 0%: a wrong Greek
invoice.

- `Product.vat` is required on every write path and **NOT NULL in the database**.
- A `Vat` row in use cannot be deleted (`PROTECT`); the admin lists the products and offers no confirm button.
  There is no API that deletes a rate.
- Both product serializers require `vat` (a PATCH may leave it out, never clear it), and the admin form does.
- `Vat.value` is unique, and the admin form shows a repeated rate as an error. The standard rate is
  `vat.constants.STANDARD_VAT_RATE` (24%, myDATA category 1), and every store has its row, because a `Vat` row
  has only a value. The demo-store seed uses it and refuses to run without it.
- So no code handles a product without a rate (`Product.vat_percent` is `self.vat.value`), because none can
  exist.

## The demo store's price history

The demo catalogue is seeded already marked down, so the rule above would announce nothing. The
`price-history` step of `manage.py seed_demo_store` (`src/devtools/demo_price_history.py`) records, for every
marked-down demo product, a full-price spell from before the look-back window to where the reduction starts.
The rest comes from `sync_product_prices`, as in the app.

- It is demo-only: it deletes and back-dates spells, which the platform never does, and touches only `demo-`
  products. Running it again changes nothing.
- The nightly demo reset (`src/devtools/demo_account/reset.py`) runs it too. To repair at once:

```bash
uv run python manage.py seed_demo_store --schema demo --only price-history
uv run python manage.py seed_demo_store --schema demo --only cache-purge
```
