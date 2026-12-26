# A lower price everybody was offered

The earlier price of a reduction is the lowest one of the 30 days before it
([`product-pricing.md`](product-pricing.md)). This page is about the prices of those
days that no product page showed. The code wins over the page.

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
| a fixed amount off the whole order | no | what it takes off one product depends on the rest of the cart |
| a limit per customer or in total | yes, while uses are left | everybody can get it |
| a minimum amount, or from 2 pieces | no | an offer under a condition is outside the rule (the Code, par. 58) |
| first order only | no | it picks shoppers by what they bought before (the Code, question 33) |
| a personal or a single-use code | no | it is not published |
| buy-X-get-Y, a gift, free shipping | no | a deal on a basket |

`PromotionEngine.lowest_single_unit_discount` works it out by the cart's own rules:
a cart with one piece, with the automatic promotions alone or beside one of the
codes, since a cart holds one. The lowest of them is recorded when it is below the
page's price and the product is on sale.

## The cases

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
| `minimum-amount` | the code 20% off the order, from 1.00 | 9.92 | 6.20 | 9.92 | 37 |
| `minimum-amount-of-its-price` | the same, from 12.40 | 9.92 | 6.20 | 9.92 | 37 |
| `minimum-amount-above-its-price` | the same, from 12.41 | none | 6.20 | 12.40 | 50 |
| `automatic-with-a-minimum-amount` | 10% off the order, from 1.00 | 11.16 | 6.20 | 11.16 | 44 |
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
| `already-reduced` | a 20% markdown; after 5 days the code 20% off the order, still running | 7.94 | 6.20 | 12.40 | 50 |
| `already-reduced-and-ended` | a 20% markdown; after 5 days the code 50% off the order for 5 days, ended 2 days before the markdown goes deeper | 4.96 | 6.20 | none | none |
| `already-reduced-and-ended-higher` | the same with the code 20% off | 7.94 | 6.20 | 7.94 | 21 |
| `already-reduced-and-ended-with-it` | the same, ended by its date 2 minutes before, recorded by no run yet | 7.94 | 6.20 | 7.94 | 21 |
| `already-reduced-and-made-automatic` | the same, made automatic the day before instead | 7.94 | 4.96 | 12.40 | 60 |
| `reduced-before-it-is-recorded` | the code 20% off the order began 4 minutes before the markdown, recorded by no run yet | 9.92 | 6.20 | 9.92 | 37 |
| `reduced-before-it-is-recorded-below-its-minimum` | the same, from 10.00 | 9.92 | 6.20 | 9.92 | 37 |
| `category-moved-under-it` | the code 20% off another category, which the product's own is moved under after 3 days | 9.92 | 6.20 | 9.92 | 37 |
| `category-moved-away` | 5.00 off the products of the category above its own, which is moved away 31 days before the markdown | 7.40 | 6.20 | 12.40 | 50 |
| `category-deleted` | the code 20% off its category, which is deleted 31 days before the markdown | 9.92 | 6.20 | 12.40 | 50 |
| `reduced-while-it-runs` | the code 20% off the order; a 10% markdown the day before the one of 50% | 8.93 | 6.20 | 8.93 | 30 |
| `code-made-automatic` | the code 20% off the order is made automatic, and ended, on the day of the markdown | 9.92 | 6.20 | 9.92 | 37 |

A code made automatic (`code-made-automatic`) announces nothing on the day it
moves into the page's price: everybody could pay that price the day before.

## How it is recorded

It rides every path that moves a price
([`product-pricing.md`](product-pricing.md), "Every path that moves a price"): one plan
(`service.py: _plan`) works out both prices of a product, and `record_spells`
writes both records under the product's row lock, in the transaction of the save.
A run that finds the price of the row that is open writes nothing. A change of the
offered price alone reindexes nothing and purges no page: nothing shoppers see
moved.

**Which products a promotion touches is read by index**
(`promotion.offers.scope_product_ids`): the ones it names through its own table
(`promotion_products`, by `promotion_id`), the ones of its categories by
`product_category_ix`. On 1.2 million products, 11,998 of them in the category:

```
Bitmap Heap Scan on product_product (rows=11998)
  Recheck Cond: (category_id = ANY ('{100056,...,100066}'::bigint[]))
  ->  Bitmap Index Scan on product_category_ix (rows=11998)
Execution Time: 10 ms
```

One on the whole order has a price to record for each product, so it goes over all
of them, in the background and 500 at a time (`refresh_catalogue`): 0.4 ms a
product, about 8 minutes for 1.2 million, with 7 queries per 500. A row each is the
point of the record: `Promotion` keeps no history, so a price worked out later
would follow today's terms, category and rules instead of what was charged. A
second code, a personal code and one of a conditional promotion start no such run.

## The backfill

Run `manage.py backfill_offered_prices --all-tenants --dry-run`,
then without `--dry-run`, once the price run of `promotion` 0012 has gone (15
minutes after the deploy; it records what is offered from then on). It writes only
what the store's rows prove, for promotions that run or ended by their date in the
last 30 days (`src/product/pricing/offer_backfill.py`):

- a promotion counts from its last save, and one with a code from the code's too:
  its row says nothing of the terms before. The report names each one with an
  earlier time, and those switched off or used up since, which it cannot date;
- the product is read from its history row, and a period is written only when the
  promotions known to run then give the page price recorded for it. The others are
  counted as not proven;
- the periods end where the product's own record begins, so a second run adds
  nothing, and a reduction in force keeps its reference.
