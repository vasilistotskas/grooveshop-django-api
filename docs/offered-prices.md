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
the cart. `ProductOfferSpell` records the lower one, and only the earlier price of
a reduction reads it (`src/product/pricing/evaluation.py`):

- **a reduction that starts** counts it like the page's own among the prices of the
  30 days, and a price at or above it announces nothing (`_offered_before`);
- **a reduction that goes deeper** keeps its first reference only while the lowest
  price everybody could buy at has not risen since it began (`_lowest_rose`). A code
  that ended in between is such a rise, as a higher price on the page is, so the
  deeper reduction is a new one and counts what the code gave;
- **a reduction that does not change** keeps the reference it was given, whatever
  runs or ends beside it.

## What counts

`promotion.offers.OFFERS_PRICE`, live and with uses left:

| Offer | Counts | Why |
|---|---|---|
| a percentage, with or without a ceiling, on products, categories or the order | yes | a price reduction of each product (the notice, 2.2) |
| a fixed amount off products or categories | yes | one piece bought alone costs less |
| a minimum amount or a number of pieces that one piece meets by itself | yes, for the products that meet it | it asks for nothing more |
| any other minimum amount or number of pieces | no | an offer under a condition |
| a limit per customer or in total | yes, while uses are left | everybody can get it. A limit of 0 for each customer leaves it to nobody (`PromotionQuerySet.publicly_listable`) |
| first order only | no | it picks shoppers by what they bought before |
| a personal or a single-use code | no | it is not published |
| buy-X-get-Y, a gift, free shipping | no | a deal on a basket |
| a fixed amount off the whole order | no | by the decision of #1384, not by the texts: it names no product or category it makes cheaper. One piece bought alone does cost less with it |

`PromotionEngine.lowest_single_unit_discount` works the price out by the cart's own
rules: a cart with one piece, with the automatic promotions it earns alone or beside
one of the codes, since a cart holds one. The engine's own `basket_refusal` says
whether the piece earns a promotion. The lowest price is recorded when it is below
the page's and the product is on sale.

## The texts

Read in full on 26 December 2026: the **notice** is the Commission's guidance on
Article 6a of Directive 98/6/EC (2021/C 526/02), the **Code** the Greek Code of
Conduct on announcing price reductions (ΦΕΚ Β' 1140/12.03.2025).

| What rests on it | Text |
|---|---|
| A code everybody is shown is a price reduction | The notice, 2.3: Article 6a applies to reductions "which, even though presented as personalised, are in reality offered/announced to consumers in general", such as "discount codes to potentially all consumers visiting the brick and mortar shop or the online shop during specific periods": "'Today 20 % off when using the code XYZ'". The Code, question 34: codes «διαθέσιμων σε όλους τους καταναλωτές [...] δεν συνιστούν εξατομικευμένες μειώσεις» |
| An amount off is one as a percentage is | The notice, 1.1: "in terms of percentage (%), e.g. '20 % off' or specific amount, e.g. 'EUR 10 off'" |
| What was offered counts, sold or not | The Code, par. 16: «κρίσιμη είναι η χαμηλότερη τιμή που προσέφερε ο έμπορος [...] ανεξάρτητα από το αν συνήφθη σύμβαση με καταναλωτές στην τιμή αυτή» |
| A deeper reduction after an offer that ended is a new one | The Code, par. 20: a progressive reduction is a gradual one «χωρίς διακοπές και ασφαλώς χωρίς αυξομειώσεις». The notice, 4.3: the exception "shall be interpreted narrowly" and holds only "when the price is reduced progressively, without interruptions" |
| An unchanged one keeps its reference | The notice, 2.1: "where the price reduction lasts longer than 30 days without interruption, the 'prior' price to be indicated remains the lowest price applied during at least 30 days before the price reduction" |
| A condition leaves an offer out | The notice, 1.1: Article 6a does not apply to "tied (conditional) offers". The Code, par. 58, by example: «Έκπτωση 20% όταν αγοράζετε 2 είδη με κόκκινο αυτοκόλλητο», «Έκπτωση 50€ με παράδοση της παλιάς σας συσκευής» |
| A minimum one piece meets is no condition | Our reading: every example of the two texts asks for something more, a second piece, another product, an old one. This asks for nothing, and as a condition a minimum of 1.00 would switch the rule off |
| A first order leaves it out | The Code, question 33: a reduction is personal «εφόσον υπάρχει κάποιο εμπόδιο στην πρόσβαση (barrier to entry) όλων των καταναλωτών [...] και κρίνεται ανά περίπτωση». The notice, 2.3, names one given "upon signing up to the loyalty programme" |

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
| `never-for-a-customer` | the same, with a limit of 0 for each customer | none | 6.20 | 12.40 | 50 |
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
| `automatic-ended-by-the-markdown` | 60% off the order but for discounted products began 4 minutes before the markdown, recorded by no run yet: the markdown ends it | none | 6.20 | none | none |
| `automatic-begun-before-it-is-recorded` | 10% off the order began 4 minutes before the markdown, recorded by no run yet | none | 5.58 | 12.40 | 55 |
| `automatic-ended-before-it-is-recorded` | a 20% markdown; after 5 days 30% off the order for 5 days, ended 2 minutes before the markdown goes deeper, its end recorded by no run yet | none | 6.20 | 6.94 | 10 |
| `recorded-before-it-is-noted` | 10% off the order; a run records it 5 ms before what it offers is noted (`OfferPeriod`) | none | 5.58 | 12.40 | 55 |
| `saved-after-a-lost-note` | the same, noted by the run 5 hours after a save of the product | none | 5.58 | 12.40 | 55 |
| `repriced-after-promotions-went-off` | 10% off the order with others; the code 20% off with others; promotions are switched off, the price becomes 6.20, and the run comes 10 minutes later | 8.68 | 3.10 | 6.20 | 50 |
| `left-out-before-its-category-was-deleted` | the code 20% off the order, but for the product's category, is deleted a minute later, then the category, and no run came before | none | 6.20 | 12.40 | 50 |
| `category-moved-under-it` | the code 20% off another category, which the product's own is moved under after 3 days | 9.92 | 6.20 | 9.92 | 37 |
| `category-moved-away` | 5.00 off the products of the category above its own, which is moved away 31 days before the markdown | 7.40 | 6.20 | 12.40 | 50 |
| `category-deleted` | the code 20% off its category, which is deleted 31 days before the markdown | 9.92 | 6.20 | 12.40 | 50 |
| `reduced-while-it-runs` | the code 20% off the order; a 10% markdown the day before the one of 50% | 8.93 | 6.20 | 8.93 | 30 |
| `code-made-automatic` | the code 20% off the order is made automatic, and ended, on the day of the markdown | 9.92 | 6.20 | 9.92 | 37 |

A code made automatic (`code-made-automatic`) announces nothing on the day it
moves into the page's price: everybody could pay that price the day before.

## The offer's row on the product's page

"Offers for this product" announces each offer (`GET /api/v1/promotion/product/{id}`),
and one that asks for nothing more is a reduction of that product's price. So its row
says three things (`src/product/pricing/offer_prices.py`):

- `price`: one piece in a cart of its own with the offer, by the cart's own engine. Null
  when the offer is no price of one piece: it has a condition the piece does not meet, the
  cart gives another one instead, or the product cannot be bought now;
- `priorPrice`: the lowest price everybody could pay in the 30 days on sale before the
  offer began. Null when nothing may be announced, and the row then says neither a
  percentage nor an amount off;
- `announcedDiscountPercent`: whole percent between the two, rounded down.

`/offers`, a newsletter and the checkout's list announce an offer in general and say no
price: the notice, 2.2, asks for the earlier price of each product "at the point of
sale, i.e. on the respective price tags in shops or price sections in online shop
interfaces". An automatic amount ("5.00 off") has its price on the row like a code:
neither text sets it apart from a percentage.

**When the offer began** is the start of its unbroken `OfferPeriod` rows that cover the
product, back to the last one that took less off than the row before it
(`promotion.offer_periods.offered_since`): a new name or code goes on, better terms too,
worse ones begin anew. It is not before the product came into the category it has. **The reduction** begins then, or later
(`evaluation.py: prior_price_of_offer`): at a rise of the lowest price everybody could
pay, at a drop of it after more than 60 days or across time off sale, or at a return
after 30 days off sale. A later start counts the offer's own price before it, so it can
only lower the earlier price or withhold it.

Nothing is stored for it. What it reads is never changed: the two price records only grow,
and the `OfferPeriod` rows of a promotion that is offered are kept. So the answer stays
what it was, and a store with an offer on the whole order needs no row for each product.

**A wholesale customer** gets the same answer: the route is public and the storefront
caches it for everybody, so the three are the consumer's, whom article 6a protects. The
storefront leaves them out for a shopper it shows a wholesale price of that product
(`GET /b2b/prices` answered one), whether or not the store lets promotions combine with
wholesale prices: the offer then comes off another price.

An offer that ran before `OfferPeriod` was kept has that release as its start, and so no
earlier price until it begins anew.

In each case the product is **12.40** and was on sale for 60 days, and the offer runs for
10 days unless the case says more (`tests/integration/product/pricing/test_offer_row_table.py`,
which reads the amounts from this table).

| Case | What happens | Price with it | Earlier price | Percent |
|---|---|---|---|---|
| `code` | the code 20% off the order | 9.92 | 12.40 | 20 |
| `amount` | 5.00 off the product, with no code | 7.40 | 12.40 | 40 |
| `ceiling` | the code 50% off the order, at most 3.00 | 9.40 | 12.40 | 24 |
| `after-a-smaller-one` | a code 20% off for 10 days, a week with none, then the code 25% off | 9.30 | 9.92 | 6 |
| `after-a-better-one` | the same with 25% first and then the code 20% off | 9.92 | none | none |
| `on-sale-for-20-days` | the code 20% off for a product that was on sale for 20 days | 9.92 | none | none |
| `from-two-pieces` | the code 20% off from 2 pieces | none | none | none |
| `first-order` | the code 20% off a first order | none | none | none |
| `a-minimum-it-does-not-meet` | the code 20% off from 13.00 | none | none | none |
| `a-minimum-it-meets` | the code 20% off from 1.00 | 9.92 | 12.40 | 20 |
| `renamed` | the code 20% off gets another name after 5 days | 9.92 | 12.40 | 20 |
| `another-code` | the promotion gets another code after 5 days, and the first is withdrawn | 9.92 | 12.40 | 20 |
| `made-better` | the code 20% off gives 25% after 5 days | 9.30 | 12.40 | 25 |
| `made-better-after-60-days` | the same after 61 days | 9.30 | 9.92 | 6 |
| `made-worse` | the code 25% off gives 20% after 5 days | 9.92 | none | none |
| `made-worse-beside-a-better-one` | the same, with another code 50% off from the 3rd day | 9.92 | none | none |
| `made-automatic` | the code 20% off the product, at most 5.00, needs no code after 5 days | 9.92 | 12.40 | 20 |
| `switched-off-and-on` | the code 20% off, off for 3 days between | 9.92 | none | none |
| `switched-off-and-on-beside-a-better-one` | the same, with another code 50% off from the 3rd day | 9.92 | none | none |
| `starts-later` | the code 20% off, from the 5th day | 9.92 | 12.40 | 20 |
| `added-to-its-list-later` | the code 20% off another product; after 3 days this one becomes 9.92, and 2 days later the code takes it too | 7.94 | 9.92 | 19 |
| `moved-into-its-category` | the code 20% off another category; after 3 days the product becomes 9.92, and 2 days later moves into it | 7.94 | 9.92 | 19 |
| `page-price-rises` | the code 20% off; after 5 days the product becomes 13.64 | 10.91 | none | none |
| `page-price-falls` | the code 20% off; after 5 days the product becomes 11.16 | 8.93 | 12.40 | 27 |
| `already-reduced` | a 20% markdown; after 5 days the code 20% off | 7.94 | 9.92 | 19 |
| `beside-an-automatic-one-alone` | 10% off the order alone; the code 20% off alone | 9.92 | 12.40 | 20 |
| `beside-an-automatic-one-together` | the same, both with others | 8.68 | 12.40 | 30 |
| `worth-less-than-the-page` | 20% off the order alone; the code 10% off alone | none | none | none |
| `beside-a-better-code` | the code 10% off; after 5 days another of 20% as well | 11.16 | 12.40 | 10 |
| `after-a-better-code-beside-it` | the same, the other one ended after 3 days | 11.16 | none | none |
| `sold-out` | the code 20% off; sold out after 5 days | none | none | none |
| `sold-out-for-a-week` | the same, sold out for 7 days and back | 9.92 | 12.40 | 20 |
| `sold-out-for-30-days` | the same, sold out for 30 days and back | 9.92 | none | none |
| `wholesale` | the code 20% off; a wholesale price of 3.00 | 9.92 | 12.40 | 20 |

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

One on the whole order has a price to record for each product, so a run goes over all
of them, in the background: 0.2 to 0.5 ms a product, so 4 to 11 minutes for 1.2
million, in tasks of 2 to 6 seconds. A row each is the point of the record:
`Promotion` keeps no history, so a price worked out later would follow today's
terms, category and rules instead of what was charged. A second code, a personal
code, one of a promotion no single piece earns, and the window of a promotion that
lowers no price start no such run.

**Every run over the whole catalogue goes one way**
(`promotion.offer_sync.request_catalogue_run`): a promotion on the whole order, the
nightly reconciliation, promotions switched off or on, a release that changes what a
price counts. A store has one run at a time, under a lease in Redis. Each task
records one slice of products by id (`CATALOGUE_SLICE`, 10,000), hands the lease to
the next under a new token and queues it, so other tasks get their turn between two:

- what is asked while a run is under way waits for its end, and all of it together
  starts one more: the run may have passed products already;
- of two copies of a message only the first goes on, since the other's token is
  spent;
- a run that was killed keeps its marks, and the window sweep starts it again once
  its lease has ended (`CELERY_TASK_TIME_LIMIT`);
- the sweep only asks for a run, so its cursor moves at once and the next sweep
  asks for nothing more.

**The index is told only of what moved.** A code published, withdrawn, or used up (its
own limit or its promotion's in total), or whose window opens or closes changes no page: its products have a price to record,
and only those whose page shows another one are reindexed. An automatic promotion
also decides whether a product is on offer, so its products are reindexed, moved or
not.

**A save knows more than the last run.** A promotion is recorded seconds to five
minutes after it starts or ends, and a cart does not wait for that. So a save first
brings both records up to what everybody could pay until that moment, as a run would
have, and its own change follows a microsecond later (`service.py: plan_for_save`).
So does whatever comes at the moment of the last change, or before it by a clock a
little behind (`_History.not_before`): no price anybody could pay is a row that ends
as it begins, which nothing would count.
A markdown saved in those minutes counts a promotion that began in them, automatic
or with a code, and goes deeper as a new reduction when one ended in them. The
preview of a catalogue file plans the same two steps (`preview_plans`), so it says
what the save will do.

**Two codes changed at once.** A run is asked for when a promotion's first published
code appears and when its last one goes. Two transactions that change one code each
do not see each other's change, so the question is asked in the transaction and again
after its commit (`promotion.offer_sync.queue_code_refresh`).

**What was offered, and when** (`promotion.models.OfferPeriod`). `Promotion` and its
codes hold what is offered now, and a run comes seconds to minutes after the change it
records, or hours after it when the workers were down. By then the code may be
withdrawn, the terms edited or the promotion deleted. So each change leaves a row with
the terms as they were, the products and categories they covered and the window, right
after it commits (`promotion.offer_periods.record_offer_periods`, before the marks of
`queue_refresh`):

- it compares all that is offered with the rows that are open, so it does not matter
  which change called it: a promotion, its lists, its codes, its uses, the category
  tree, the store's switch or its plan;
- it runs once for a transaction, after it commits: a promotion saved with its lists is
  one row, and the steps between, which nobody could see, are none;
- one that is lost (the process died between the commit and the note) is made up for by
  the next change or run, from the moment it finds it. So an offer never seems to begin
  too early, but one whose beginning and end are both lost leaves nothing. A run that
  finds a difference logs a warning with the promotions;
- a name, a description or a limit that is not reached begins no row, so the start of
  the open one says since when these terms run;
- a deleted promotion's rows stay, with its number.

**A run and a save replay it** (`service.py: _replay`). Each works out what the product
cost at every moment an offer on it began or ended since its records were complete, in
order, with what was offered then, and only then at the present. So a code that was
published for five seconds has its row, a window has its own times and not the sweep's,
and both records say when a price really began.

Nothing is worked out for a time the product was something else, since a row is legal
evidence. The replay starts at the latest of:

- the last change of one of its two records;
- the last save that touched its price, whether or not that changed it
  (`Product.priced_at`: such a save replays first), or the deletion of its category,
  which empties it without a save (`service.py: end_prices_with_category`);
- the last change of its VAT rate;
- the start of the last run over every product that ended (`core.models.SweepCursor`).

**A moment that is recorded is not worked out again.** A save and a run read the present
from the live promotions, and what is kept of them can be a moment behind, so the replay
takes only the moments an offer began or ended after it. The change of a VAT rate is the
one moment that no record holds yet.

What it misses:

- rows changed by hand in the database, until the next run;
- an offer that ended before the VAT rate changed, or before the product's category was
  deleted, and had no run or save in between;
- after a release that served and was rolled back, when an offer ended meanwhile: its
  row ends with the next deploy.

**How long the rows are kept.** The replay reads what ended after the records of every
product were last complete, and the rows of a promotion that is offered now say since when
its terms run. At the end of a run over every product the others go
(`offer_periods.py: forget_unread_periods`): nothing reads them, and the legal record is
the two of the product.

**What it costs** (1.2 million products, one core of a development PC, 27 December
2026). A run where no offer moved takes 0.16 ms a product, so 3 minutes for them all.
After an offer on the whole order began and ended twice since the last run it takes 0.45
ms, so 9 minutes, in slices as before: each beginning or end is 0.07 ms a product, once.
A save of one product takes 23 to 29 ms with its queries whether or not an offer moved,
two of them for the replay: the last run's moment and the rows since it.

## The backfill

`manage.py backfill_offered_prices --all-tenants` is a step of the deploy
(`manage.py prepare_release`, [`migrations.md`](migrations.md)): it runs after the
migrations and before a pod of the release that reads the record serves. A reduction
keeps the earlier price it began with, so one that began before the backfill would
name a price higher than everybody had paid, however soon after the deploy somebody
ran it. A store it fails for stops the deploy, and the release before goes on
serving. `--dry-run` writes nothing and prints the same report, which the log of
the deploy has too.

**The release may not serve after it.** A later step can stop the deploy, and the
release before then writes nothing here until the next deploy. So:

- every row it writes is closed, at the latest at the moment it runs: an offer that
  still runs is never said to run on;
- a later run goes on from the end of a product's last row, and proves what came
  after it like the rest. One at the same moment adds nothing;
- a product whose row is open has the live record, and is left alone;
- each run queues the price run that records what is offered from then on, due 15
  minutes later (`offer_backfill.queue_price_run`). One waits for each store, for the
  last try. A migration would queue it once, and a deploy that stopped would use it up.

The minutes between the step and that run are in no row, unless a save of the product
records them. A gap can only make a deeper reduction a new one, whose earlier price is
the same or lower.

**What it cannot tell:** a release that did serve and was then rolled back leaves its
rows open, as if the offers went on. The price run of the next deploy closes them; what
was offered in between, when it was lower, is missing.

**How long it takes:** 95 seconds for 100,000 products with an offer on the whole
order (3 prices and 11 history rows each, one core of a development PC, 27 December
2026), 25 seconds when there is nothing to add. The hook has 30 minutes for its three
tries together. An offer on products or categories reads only those.

The step and the command go once production has run them (#1461).

It writes only what the store's rows prove for the last 30 days, since a row is legal
evidence (`src/product/pricing/offer_evidence.py`, `offer_backfill.py`):

| What | Proven by | Otherwise |
|---|---|---|
| promotions were on | the admin's log of the store's switch, and the history of its plan | nothing is written, and every promotion that runs is named |
| what a promotion offered, and to which products | its row since it was last saved. A change of one of its lists dates it too (`src/promotion/signals.py`), one made while they are read included | it counts from then, and the report says that what came before is not recorded. One saved in the 30 days that offers nobody a lower price now is named, whether or not it did before |
| its code was published, where it needs one | the code's row since it was last saved | named: a code switched off, or no code left |
| uses were left | a limit the uses never reached, or none made or given back in the 30 days | named |
| the categories above a product | the last save of one of them | the period is cut there. A category that is gone proves nothing |
| the product's own price, VAT, markdown and category | its history row at that moment, and the page price recorded then, which the engine has to reach with the promotions known. The row of the save that began a price comes a moment after it: where it and the row before both explain the price, they must give the same offer | the period is counted as not proven |

A product that has left a promotion's category counts for the time it was in it. A
reduction in force keeps its reference.

**What leaves no row cannot be named:** a promotion that was deleted, a use staff
deleted, a row changed by hand in the database, a category moved out from under one
that a promotion lists, and a list of a promotion changed by
hand before the release that dates it (the admin and the AI apps save the promotion
first, so theirs are dated).
