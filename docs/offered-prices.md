# A lower price everybody was offered

The earlier price of a reduction is the lowest one of the 30 days before it
([product-pricing.md](product-pricing.md)). Two offers make a product cheaper without lowering the price of
its page. Read this before you change which offers count, what the offer's row on a product page says, or how
either is recorded.

- **An amount given once per order** (a fixed amount off products or categories, or a percentage with a
  ceiling): one piece in a cart of its own costs less, a second one more.
- **A code every shopper is shown** (`promotion.managers.code.publishable_code_q`, with uses left). "20% off
  with SUMMER" is not a personal discount (Commission notice 2021/C 526/02, section 2.3; Code of Conduct, ΦΕΚ
  Β' 1140/2025, questions 33 and 34).

The page keeps the price every cart holds to, and so do the feeds, search and cart. `ProductOfferSpell`
records the lower one, and only the earlier price of a reduction reads it (`src/product/pricing/evaluation.py`):

| The reduction | Rule |
|---|---|
| Starts | Counts the offered price like the page's own among the prices of the 30 days; a price at or above it announces nothing (`_offered_before`) |
| Goes deeper | Keeps its first reference only while the lowest price everybody could buy at has not risen since it began (`_lowest_rose`). A code that ended in between is such a rise, so the deeper reduction is a new one |
| Does not change | Keeps the reference it was given, whatever runs or ends beside it |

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
| a fixed amount off the whole order | no | our decision, not the texts': it names no product or category it makes cheaper. One piece bought alone does cost less with it |

`PromotionEngine.lowest_single_unit_discount` works out the price by the cart's own rules: a cart with one
piece, with the automatic promotions it earns alone or beside one code, since a cart holds one. The engine's
`basket_refusal` says whether the piece earns a promotion. The lowest price is recorded when it is below the
page's and the product is on sale.

## The legal texts

The **notice** is the Commission's guidance on Article 6a of Directive 98/6/EC (2021/C 526/02). The **Code**
is the Greek Code of Conduct on announcing price reductions (ΦΕΚ Β' 1140/12.03.2025).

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

In each case the product is **12.40** and was on sale for 60 days. The offer runs for the 10 days before a
50% markdown unless the case says more, and "alone" and "with others" are as in
[promotions.md](promotions.md). Each is a test
(`tests/integration/product/pricing/test_offered_price_table.py`, which reads the amounts from this table).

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
| `begun-beside-a-lost-note` | 10% off the order, noted by the run 5 hours after a save of the product; the code 20% off the order, made before it, begins in between | 9.92 | 5.58 | 12.40 | 55 |
| `repriced-after-promotions-went-off` | 10% off the order with others; the code 20% off with others; promotions are switched off, the price becomes 6.20, and the run comes 10 minutes later | 8.68 | 3.10 | 6.20 | 50 |
| `left-out-before-its-category-was-deleted` | the code 20% off the order, but for the product's category, is deleted a minute later, then the category, and no run came before | none | 6.20 | 12.40 | 50 |
| `category-moved-under-it` | the code 20% off another category, which the product's own is moved under after 3 days | 9.92 | 6.20 | 9.92 | 37 |
| `category-moved-away` | 5.00 off the products of the category above its own, which is moved away 31 days before the markdown | 7.40 | 6.20 | 12.40 | 50 |
| `category-deleted` | the code 20% off its category, which is deleted 31 days before the markdown | 9.92 | 6.20 | 12.40 | 50 |
| `reduced-while-it-runs` | the code 20% off the order; a 10% markdown the day before the one of 50% | 8.93 | 6.20 | 8.93 | 30 |
| `code-made-automatic` | the code 20% off the order is made automatic, and ended, on the day of the markdown | 9.92 | 6.20 | 9.92 | 37 |

A code made automatic (`code-made-automatic`) announces nothing on the day it moves into the page's price:
everybody could pay that price the day before.

## The offer's row on the product page

"Offers for this product" (`GET /api/v1/promotion/product/{id}`) announces each offer, and one that asks for
nothing more is a reduction of that product's price. `standing` says what the row is, by what the cart of one
piece gets at the checkout (`PromotionEngine.single_unit_carts`: the same candidates, the code with its own
identity, a shopper nobody knows yet):

| `standing` | When | What the row may say |
|---|---|---|
| `PRICE` | that cart gets the offer | `price`, what the piece then costs |
| `OUTDONE` | another offer gives that cart as much or more, or this one does not combine with it | neither a price, a percentage nor an amount: the checkout refuses the code |
| `UNAVAILABLE` | the product cannot be bought now | the same |
| `TERMS` | the offer asks for more (a second piece, a minimum the piece does not meet, a first order), takes nothing off one piece (a free product, a percentage that is less than a cent), or is no price of a product (free shipping, a gift, an amount off the whole order) | its own terms, "-20%" included: article 6a leaves conditional offers out |

Beside `price` stand:

- `priorPrice`: the lowest price everybody could pay in the 30 days on sale before the reduction began. Where
  null, no reduction may be announced and the row says the price alone;
- `announcedDiscountPercent`: the whole percent between the two, rounded down;
- `pricePerUnit`: both prices per kilogram, litre and so on ([price-per-unit.md](price-per-unit.md)).

`validUntil` is until when a copy of the row may be shown: the first end among the promotions it rests on (the
offer and those the cart gets with it or in its place). One can be in the page's price with no row ("10% off
everything" beside the code), so `endsAt`, the offer's own end, does not say it. It covers ends only: a better
offer that starts reaches an open page at its next read.

- Every row says `usageLimitPerCustomer`, because one response serves everybody and cannot know who has used
  theirs.
- A wholesale customer gets the same answer: the route is public and cached for everybody, so the prices are
  the consumer's. The storefront leaves them out for a shopper it shows a wholesale price of that product
  (`GET /b2b/prices` answered one), because the offer then comes off another price.
- `/offers`, a newsletter and the checkout's list announce an offer in general and say no price, because the
  notice, 2.2, asks for the earlier price of each product "at the point of sale, i.e. on the respective price
  tags in shops or price sections in online shop interfaces". An automatic amount ("5.00 off") has its price
  on the row like a code.

### When a reduction is announced

**Only for the offer that gives the lowest price everybody can pay now, and only as the two price records
prove it.** That lowest price is one line through time, on the page or with an offer beside it, and
`ProductPriceSpell` and `ProductOfferSpell` hold all of it. The page's own rule is asked of that line
(`evaluation.py: prior_price_with_offer`):

- **The reduction begins** when an offer first makes the piece cheaper than its page while shoppers can buy
  it. It begins anew at a rise of the lowest price, at a drop more than 60 days after the start or across
  time off sale, and at a return after 30 days off sale.
- **A further drop keeps its reference**, whichever offer makes it: a price is reduced, not a promotion.
- **The 30 days end where the offer is known not to have run yet** (`ProductOfferSpell.began_after`), and
  every price since is one of them. A change's note can be lost, so an offer can have begun before its record.
  Each run over every product (one a night at least) first compares all that is offered with the periods
  kept, so a period that begins later began after that run (`OfferPeriod.began_after`). A longer window only
  lowers the earlier price. What a save of the product makes begins with it, and a window's opening is a
  moment of its own.
- **With no such moment nothing is announced:** an offer that ran before the periods were kept, or one a
  request finds and no period explains.

The request works out what a run would record now (`service.py: lowest_offer_now`) and writes nothing, so a
change no run has recorded counts at once.

**Why the lowest price and not each offer's own history.** An offer's course (since when one piece earned
it, at what price, beside which others) is in no record and would be worked out from the terms, prices and
categories of the time, and each was wrong in some case. The law measures "the lowest price applied by the
trader", which is recorded as it happens, and the page decides by the same line.

**What a shopper does not see:** an offer that is not the cheapest shows its price with no percentage, even
where a reduction could be proven for it. So does a lawfully announced offer that goes on after a better one
beside it ended, because the lowest price has risen.

Nothing is stored for the answer, and what it reads is only added to. The start is fixed once recorded, so
the answer changes with a price, not with time.

In each case below the product is **12.40** and was on sale for 60 days, and the offer runs for 10 days
unless the case says more (`tests/integration/product/pricing/test_offer_row_table.py`, which reads the
answers from this table). "Lost" is a change whose process died before it was noted.

| Case | What happens | The row is | Price | Earlier price | Percent |
|---|---|---|---|---|---|
| `code` | the code 20% off the order | `PRICE` | 9.92 | 12.40 | 20 |
| `amount` | 5.00 off the product, with no code | `PRICE` | 7.40 | 12.40 | 40 |
| `ceiling` | the code 50% off the order, at most 3.00 | `PRICE` | 9.40 | 12.40 | 24 |
| `after-a-smaller-one` | a code 20% off for 10 days, a week with none, then the code 25% off | `PRICE` | 9.30 | 9.92 | 6 |
| `after-a-better-one` | the same with 25% first and then the code 20% off | `PRICE` | 9.92 | none | none |
| `on-sale-for-20-days` | the code 20% off for a product that was on sale for 20 days | `PRICE` | 9.92 | none | none |
| `from-two-pieces` | the code 20% off from 2 pieces | `TERMS` | none | none | none |
| `first-order` | the code 20% off a first order | `TERMS` | none | none | none |
| `a-minimum-it-does-not-meet` | the code 20% off from 13.00 | `TERMS` | none | none | none |
| `a-minimum-it-meets` | the code 20% off from 1.00 | `PRICE` | 9.92 | 12.40 | 20 |
| `renamed` | the code 20% off gets another name after 5 days | `PRICE` | 9.92 | 12.40 | 20 |
| `another-code` | the promotion gets another code after 5 days, and the first is withdrawn | `PRICE` | 9.92 | 12.40 | 20 |
| `made-better` | the code 20% off gives 25% after 5 days | `PRICE` | 9.30 | 12.40 | 25 |
| `made-better-after-60-days` | the same after 61 days | `PRICE` | 9.30 | 9.92 | 6 |
| `made-worse` | the code 25% off gives 20% after 5 days | `PRICE` | 9.92 | none | none |
| `made-worse-beside-a-better-one` | the same, with another code 50% off from the 3rd day | `PRICE` | 9.92 | none | none |
| `made-automatic` | the code 20% off the product, at most 5.00, needs no code after 5 days | `PRICE` | 9.92 | 12.40 | 20 |
| `switched-off-and-on` | the code 20% off, off for 3 days between | `PRICE` | 9.92 | none | none |
| `switched-off-and-on-beside-a-better-one` | the same, with another code 50% off from the 3rd day | `PRICE` | 9.92 | none | none |
| `starts-later` | the code 20% off, from the 5th day | `PRICE` | 9.92 | 12.40 | 20 |
| `added-to-its-list-later` | the code 20% off another product; after 3 days this one becomes 9.92, and 2 days later the code takes it too | `PRICE` | 7.94 | 9.92 | 19 |
| `moved-into-its-category` | the code 20% off another category; after 3 days the product becomes 9.92, and 2 days later moves into it | `PRICE` | 7.94 | 9.92 | 19 |
| `page-price-rises` | the code 20% off; after 5 days the product becomes 13.64 | `PRICE` | 10.91 | none | none |
| `page-price-falls` | the code 20% off; after 5 days the product becomes 11.16 | `PRICE` | 8.93 | 12.40 | 27 |
| `already-reduced` | a 20% markdown; after 5 days the code 20% off | `PRICE` | 7.94 | 9.92 | 19 |
| `beside-an-automatic-one-alone` | 10% off the order alone; a minute later the code 20% off alone | `PRICE` | 9.92 | 11.16 | 11 |
| `beside-an-automatic-one-together` | the same, both with others | `PRICE` | 8.68 | 11.16 | 22 |
| `worth-less-than-the-page` | 20% off the order alone; the code 10% off alone | `OUTDONE` | none | none | none |
| `beside-a-better-code` | the code 10% off; after 5 days another of 20% as well | `PRICE` | 11.16 | none | none |
| `after-a-better-code-beside-it` | the same, the other one ended after 3 days | `PRICE` | 11.16 | none | none |
| `after-a-cheaper-day` | the product is 9.92 for one day, 30 days before the code 20% off | `PRICE` | 9.92 | none | none |
| `after-a-cheaper-day-found-by-a-run` | the same; the note of the code is lost, and a run finds it 4 days later | `PRICE` | 9.92 | none | none |
| `made-worse-beside-a-better-one-found-by-a-run` | as in `made-worse-beside-a-better-one`; the note of the change is lost, and a run finds it 5 days later | `PRICE` | 9.92 | none | none |
| `starts-after-a-run-found-it` | the code 20% off, from the 5th day; its note is lost, and a run finds it on the 3rd | `PRICE` | 9.92 | 12.40 | 20 |
| `sold-out` | the code 20% off; sold out after 5 days | `UNAVAILABLE` | none | none | none |
| `sold-out-for-a-week` | the same, sold out for 7 days and back | `PRICE` | 9.92 | 12.40 | 20 |
| `sold-out-for-30-days` | the same, sold out for 30 days and back | `PRICE` | 9.92 | none | none |
| `wholesale` | the code 20% off; a wholesale price of 3.00 | `PRICE` | 9.92 | 12.40 | 20 |
| `the-better-code-beside-it` | the row of that other code, 20%, begun beside one of 10% | `PRICE` | 9.92 | 12.40 | 20 |
| `begun-before-the-run` | the code 20% off is a minute old, and no run came | `PRICE` | 9.92 | 12.40 | 20 |
| `another-code-before-the-run` | the code 20% off for a minute, then the code 10% off, and no run came | `PRICE` | 11.16 | none | none |
| `rate-rises-before-the-run` | the code 20% off; after 5 days the 24% rate itself becomes 30%, and no run came | `PRICE` | 10.40 | none | none |
| `found-by-another-change` | as in `after-a-cheaper-day`; the code's note is lost, and 4 days later another promotion is changed | `PRICE` | 9.92 | none | none |
| `resumed-and-lost` | the code 20% off is switched off for a minute after 5 days, and its return is lost | `PRICE` | 9.92 | none | none |
| `earned-after-a-rise` | the code 20% off from 13.00; the product becomes 11.16, and 5 days later 13.64 | `PRICE` | 10.91 | 11.16 | 2 |
| `not-on-a-markdown` | the code 20% off all but discounted products, made during a 10% markdown that ends 5 days later | `PRICE` | 9.92 | 11.16 | 11 |
| `dearer-beside-a-free-one` | the code 20% off; after 2 days another code of 100% as well, and 3 days later the product becomes 13.64 | `PRICE` | 10.91 | none | none |
| `begun-while-sold-out-for-long` | sold out for 31 days; the code 20% off begins 2 days before it is back | `PRICE` | 9.92 | none | none |
| `begun-while-sold-out` | the same, sold out for 10 days | `PRICE` | 9.92 | 12.40 | 20 |
| `tied-with-an-automatic-one` | 20% off the order alone; the code 20% off alone, first by its priority | `OUTDONE` | none | none | none |
| `beside-an-amount-off-the-order` | 2.00 off the order with others, with no code; the code 20% off with others | `PRICE` | 7.92 | none | none |
| `amount-off-the-order` | 5.00 off the order, with no code | `TERMS` | none | none | none |
| `free-shipping` | free shipping | `TERMS` | none | none | none |
| `amount-beaten-by-the-page` | 20% off the order alone; 1.00 off the product alone, with no code | `OUTDONE` | none | none | none |
| `sold-out-from-two-pieces` | the code 20% off from 2 pieces, sold out | `TERMS` | none | none | none |
| `moved-to-another-category` | the code 20% off the order; after 5 days the product moves to another category | `PRICE` | 9.92 | 12.40 | 20 |
| `once-per-customer` | the code 20% off, once for each customer | `PRICE` | 9.92 | 12.40 | 20 |
| `free-product` | the code 20% off the order, for a product that costs nothing | `TERMS` | none | none | none |
| `less-than-a-cent` | the code 1% off, for a product of 0.12 | `TERMS` | none | none | none |

## How it is recorded

It rides every path that moves a price ([product-pricing.md](product-pricing.md)): one plan
(`service.py: _plan`) works out both prices of a product, and `record_spells` writes both records under the
product's row lock, in the transaction of the save.

- A run that finds the price of the open row writes nothing.
- A run that records an offered price alone reindexes and purges nothing, because only the offer's row says
  it, and the row works out what no run has recorded yet. The row is purged by what changes it: a
  promotion's save, window or limit (`promotions`), the product's save (`products`) and the category tree
  (`categories`).
- A reader that locks no product reads the periods first, then both records in one statement
  (`lowest_offer_now`, `preview_plans`, `_stored_spells`), because a run writes both in one transaction. A
  catalogue file's preview, for staff alone, can miss one for a moment.
- A promotion's products are found by index (`promotion.offers.scope_product_ids`): the ones it names through
  `promotion_products`, the ones of its categories by `product_category_ix`.

### Runs over every product

A promotion on the whole order has a price to record for every product, so a run goes over all of them, in
the background, and takes minutes on a million products. A row each is the point of the record:
`Promotion` keeps no history. A second code, a personal code, a promotion no single piece earns, and the
window of a promotion that lowers no price start no such run.

Every whole-catalogue run goes one way (`promotion.offer_sync.request_catalogue_run`): a promotion on the
whole order, the nightly reconciliation, promotions switched off or on, and a release that changes what a
price counts. A store has one run at a time, under a lease in Redis. Each task records a slice of
`CATALOGUE_SLICE` (10,000) products by id, hands the lease to the next under a new token and queues it, so
other tasks get their turn between two.

- What is asked during a run waits for its end and starts one more, because the run may have passed
  products already.
- Of two copies of a message only the first goes on, since the other's token is spent.
- A killed run keeps its marks, and the window sweep starts it again once its lease ends
  (`CELERY_TASK_TIME_LIMIT`).
- The sweep only asks for a run, so its cursor moves at once.

The index is told only of what moved. A code that begins, ends or is used up changes no page, so only
products whose page shows another price are reindexed. An automatic promotion also decides whether a product
is on offer, so its products are reindexed, moved or not.

### A save knows more than the last run

A promotion is recorded seconds to five minutes after it starts or ends, and a cart does not wait. So a save
first brings both records up to what everybody could pay until that moment, as a run would, and its own
change follows a microsecond later (`service.py: plan_for_save`). The same holds for anything at the moment of
the last change, or before it by a clock a little behind (`_History.not_before`), because a price nobody could
pay is a row that ends as it begins.

A markdown saved in those minutes counts a promotion that began in them, automatic or with a code, and goes
deeper as a new reduction when one ended in them. A catalogue file's preview plans the same two steps
(`preview_plans`), so it says what the save will do.

A run is asked for when a promotion's first published code appears and when its last one goes. Two
transactions that each change one code do not see each other, so the question is asked in the transaction and
again after its commit (`promotion.offer_sync.queue_code_refresh`).

### What was offered, and when (`promotion.models.OfferPeriod`)

`Promotion` and its codes hold what is offered now, and a run comes after the change it records, by hours if
the workers were down. So each change leaves a row with the terms, the products and categories covered and
the window as they were, right after it commits (`promotion.offer_periods.record_offer_periods`, before
`queue_refresh`'s marks):

- It compares all that is offered with the open rows, so it does not matter which change called it:
  promotion, lists, codes, uses, category tree, store switch or plan.
- It runs once per transaction, after commit: a promotion saved with its lists is one row. A promotion saved
  while it is read is left to that change's note, which waits for this one.
- A lost note (the process died between commit and note, or the note failed) is made up by the next change or
  run, from the moment it finds it, so an offer never seems to begin too early. A run that finds a difference
  logs a warning.
- A name, a description or a limit not reached begins no row. A deleted promotion's rows stay.
- Each row says the last run that did not find the offer (`began_after`).

A run and a save **replay** these rows (`service.py: _replay`): what the product cost at every moment an offer
on it began or ended since its records were complete, in order, and only then the present. So a code published
for five seconds has its row, and a window has its own times, not the sweep's.

**What is kept is believed when it explains the price that was seen, or from the next note on.** A row proves
its offer and its end; no row proves nothing. A save and a run read the live promotions, so what they recorded
was the price; where the rows give another, a row is missing, and they only add a lower price, never a higher
one in place of what was seen. Each note makes the rows whole again. So a lost note costs a record too low for
a while, or a lower price nobody saw, never one a save or run had recorded. One exception: the rows can explain
the price seen by coincidence (of two equal offers that do not combine, one's note is lost and the other's
window ends). The higher price is recorded until the next note, and the reduction loses its earlier price,
which is the safe side of the law.

Nothing is worked out for a time the product was something else, because a row is legal evidence. The replay
starts at the latest of:

- the last change of either record;
- the last save that touched its price, changed or not (`Product.priced_at`), or the deletion of its
  category (`service.py: end_prices_with_category`);
- the last change of its VAT rate;
- the start of the last run over every product that ended (`core.models.SweepCursor`). A store none has ended
  in yet kept what it offered from its first day, so nothing bounds it there.

### What the replay misses

The first four are how a lost note can leave an earlier price too high.

- A rise between two offers, when a note before them was lost and no save or run came between: the second
  seems to go on from the first.
- An offer whose beginning was not noted and that still runs as the next change of a promotion starts a
  reduction: both begin with that note, so the reduction does not count the offer.
- An offer that stopped and came back on the same terms, when both notes were lost and no save or run came
  between: it seems to have gone on.
- An offer whose beginning was not noted and that ended before the next change, save or run: nothing says
  what it offered.
- Rows changed by hand in the database, until the next run.
- An offer that ended before the VAT rate changed or the product's category was deleted, with no run or save
  between.
- The end of an offer on a deleted category: the product is no longer in it when the run comes, so the price
  is recorded until that run. The record is then too low, never too high.
- What began or ended while a release from before `OfferPeriod` served, after a rollback that far: an offer
  that stopped and came back reads as one that ran on.

At the end of a run over every product, the other ended rows are deleted
(`offer_periods.py: forget_unread_periods`), because the legal record is the two of the product.
