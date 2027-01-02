# Promotions: which one a product in the cart gets

A promotion takes money off (a percentage, a fixed amount, a buy-X-get-Y), gives a free gift, or waives
shipping. Read this before you change what happens when several cover one cart: a benefit, a condition or
`stackable`. What a promotion does to the price a product page shows is in
[`docs/product-pricing.md`](product-pricing.md).

## The rule

1. **Each line of the cart is held by one promotion that does not combine, or by
   all the combining ones that cover it together**, whichever way the shopper pays
   least. `Promotion.stackable` is what the admin calls it. Two promotions that do
   not combine compete only where they cover the same line: "20% off A" and "50%
   off B" are both given.
2. **No line gets less than its best line-level discount**: a percentage without a
   ceiling, a buy-X-get-Y, or the combining percentages together. A product page
   shows only such discounts, so **it never shows less than any cart charges for
   that line**.
3. **A percentage is worked out for one unit and rounded to the cent** (half up).
   A line costs its quantity times the price on the page, to the cent.
4. **An amount given once** is a fixed amount, or a promotion whose ceiling
   (`max_discount_amount`) the cart reaches. The lines it holds get first what each
   gave up for it, then the rest by the value it covers of each. Combining amounts
   that share lines are placed so that together they give all they can, whichever
   applies first. A line stays out of an amount when the shopper pays less that way.
5. **An amount off the whole order never stands beside another order-wide discount**
   one of the two does not combine with. The lines it covers are its own, but for
   those a promotion on products or categories, or a buy-X-get-Y, holds.
6. **A minimum amount counts the whole cart; a minimum number of pieces and the
   "buy" side of a buy-X-get-Y count only the eligible units** (the promotion's
   scope, after exclusions). All of them count lines that another promotion
   holds, and a product that counts as bought keeps its own discount.
7. **A code is used only when the cart costs less with it than without it.** One
   that holds no line, or that the cart is no cheaper with, is refused with
   `discount_code_combination_disallowed`, which does not block the order.
8. **Free shipping and a free gift hold no line**: they are given beside whatever
   wins.

Of two that save the shopper the same, a promotion that does not combine holds the
line before the combining ones, one without a code before a code, then the lower
priority number, then the older. The combining ones apply in the order of their
priority.

## Where it lives

| What | Source |
|---|---|
| Which promotions a cart meets the conditions of | `src/promotion/engine/eligibility.py`, `PromotionEngine.classify` |
| What each would take off each line (`LineClaim`) | `src/promotion/engine/benefits.py: claim_for`, `src/promotion/engine/bxgy.py` |
| Who holds each line, and the split of an amount given once | `src/promotion/engine/lines.py`, pure |
| Codes, and the promotions with their lines | `src/promotion/engine/stacking.py: settle` |

Everything that names a price asks the same function: the cart, the checkout quote,
order creation, the coupon picker (`src/promotion/coupon_picker.py`), a teaser
before it is shown (`PromotionEngine._teaser_holds`), the checkout offer and the
delivery estimate (`evaluate_single_unit`), and the price records of a product
(`single_unit_discount` for the price of its page, `lowest_single_unit_discount`
for the lowest one everybody is offered, a published code included).

Splitting amounts given once for the lowest total is a knapsack problem.
`lines.py` improves the split one line at a time from a few starts, so its cost is
bounded. `tests/unit/promotion/test_lines.py` holds it against a brute-force
reference over random carts: nearly always the lowest total there is, and never a
line below rule 2.

**VAT** follows the lines. Each promotion's money lands on the lines it holds
(`CartDiscountResult.line_discounts`), checkout freezes it on the order lines
(`OrderItem.discount_allocation`), and each line's VAT is that of what is paid for
it, at its own rate.

**Limits.** A promotion is used once by an order it takes anything off, however many
lines it holds (`PromotionRedemption`). A cart whose shopper has used up a limit
per customer is judged without it. A wholesale cart gets promotions only where
`B2B_ALLOW_PROMOTIONS` is on, on its own prices; otherwise every code is refused.

## The cases

A, B and C cost 10.00 before VAT, **12.40** with 24%; the cart holds one of each
named unless it says more. "Alone" is a promotion that does not combine, "with
others" one that does. Each case is a test
(`tests/unit/promotion/test_promotions_table.py`, which reads the amounts from this
table).

| Case | Promotions | Cart | Off each product | Off in all |
|---|---|---|---|---|
| `two-products` | 20% off A alone; 50% off B alone | A, B | A 2.48, B 6.20 | 8.68 |
| `same-product` | 20% off A alone; 50% off A alone | A | A 6.20 | 6.20 |
| `both-combine` | 20% off A with others; 10% off A with others | A | A 3.72 | 3.72 |
| `combining-beat-one` | the same, and 25% off A alone | A | A 3.72 | 3.72 |
| `one-beats-combining` | the same with 40% off A alone | A | A 4.96 | 4.96 |
| `combining-order-wide` | 20% off A with others; 10% off the order with others; 25% off A alone | A, B | A 3.72, B 1.24 | 4.96 |
| `order-wide-and-product` | 10% off the order alone; 50% off B alone | A, B | A 1.24, B 6.20 | 7.44 |
| `two-order-wide` | 10% off the order alone; 20% off the order alone | A, B | A 2.48, B 2.48 | 4.96 |
| `amount-and-product` | 5.00 off the order alone; 50% off B alone | A, B | A 5.00, B 6.20 | 11.20 |
| `amount-worth-less` | the same | B | B 6.20 | 6.20 |
| `amount-worth-more` | 8.00 off the order alone; 50% off B alone | B | B 8.00 | 8.00 |
| `two-amounts` | 5.00 off the order alone; 8.00 off the order alone | A, B | A 4.00, B 4.00 | 8.00 |
| `amount-over-order-wide` | 10% off the order alone; 8.00 off the order alone | A, B | A 4.00, B 4.00 | 8.00 |
| `amount-under-order-wide` | 10% off the order alone; 2.00 off the order alone | A, B | A 1.24, B 1.24 | 2.48 |
| `combining-amount-under-order-wide` | 10% off the order alone; 8.00 off the order with others | A, B | A 4.00, B 4.00 | 8.00 |
| `combining-amounts` | 10.00 off A and B with others; 10.00 off A with others | A, B | A 12.40, B 7.60 | 20.00 |
| `combining-amount-and-product` | 5.00 off the order with others; 50% off B alone | A, B | A 5.00, B 6.20 | 11.20 |
| `amount-on-products` | 6.00 off A and B alone; 20% off A alone | A, B | A 2.48, B 6.00 | 8.48 |
| `ceiling` | 50% off the order alone, at most 5.00; 20% off A alone | A, B | A 2.48, B 5.00 | 7.48 |
| `ceiling-not-reached` | 10% off the order alone, at most 5.00; 20% off A alone | A, B | A 2.48, B 1.24 | 3.72 |
| `amount-in-full` | 5.00 off the order alone; 20% off A alone; 50% off B alone | A, B, C | A 2.48, B 6.20, C 5.00 | 13.68 |
| `buy-one-get-one` | buy one B, get one, alone; 20% off A alone | A, 2 of B | A 2.48, B 12.40 | 14.88 |
| `buy-one-get-one-anywhere` | buy any one, get one, alone; 5.00 off the order alone | A, B | A 12.40, B 5.00 | 17.40 |
| `bought-keeps-its-own` | buy one A, get B at half price, alone; 20% off A alone | A, B | A 2.48, B 6.20 | 8.68 |
| `better-than-the-free-one` | buy one B, get one, alone; 60% off B alone | 2 of B | B 14.88 | 14.88 |
| `code-beside-a-product` | the code 25% off the order alone; 50% off B alone | A, B | A 3.10, B 6.20 | 9.30 |
| `code-refused` | the same | B | B 6.20 | 6.20 |
| `code-worth-less` | the code 1.00 off the order alone; 20% off the order alone | A, B | A 2.48, B 2.48 | 4.96 |
| `code-that-saves-nothing` | the code 10% off A with others; 100% off A with others | A | A 12.40 | 12.40 |
| `code-that-would-cost-more` | 8.00 off the order alone; 50% off A alone; the code 55% off the order alone | A, B | A 6.20, B 8.00 | 14.20 |
| `condition-not-met` | 50% off B from 5 pieces, alone; 10% off the order alone | A, B | A 1.24, B 1.24 | 2.48 |
| `condition-met` | the same | A, 5 of B | A 1.24, B 31.00 | 32.24 |
| `minimum-counts-everything` | 10% off the order alone, from 20.00; 50% off B alone | A, B | A 1.24, B 6.20 | 7.44 |
| `limit-used-up` | 50% off B alone, once per customer, used before; 10% off the order alone | A, B | A 1.24, B 1.24 | 2.48 |
| `gift-and-shipping` | a free gift alone; free shipping alone; 10% off the order alone | A | A 1.24 | 1.24 |
| `emptied-line` | 100% off A with others; 10% off the order with others | A, B | A 12.40, B 1.24 | 13.64 |
| `wholesale` | 20% off A alone; 50% off B alone; wholesale 5% off, promotions allowed | A, B | A 2.36, B 5.89 | 8.25 |
| `wholesale-without` | the same, promotions not allowed | A, B | nothing | 0.00 |
