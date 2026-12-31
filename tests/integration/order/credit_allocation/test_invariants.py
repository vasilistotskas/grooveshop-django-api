"""Randomized invariants of refund credit allocation (PR #530).

Every seed builds a receipt order and applies a handful of random events
through the REAL service and ledger paths, in any order:

  dup           a second payment (a duplicate the customer made)
  receipt       the order ships and its receipt is issued and submitted
  refund        ``RefundService.refund_order`` for part of what can be
                refunded; Stripe answers, times out (a claim left PENDING)
                or loses its answer (made, but nobody knows)
  refund_full   ``refund_order`` for everything
  lines*        ``refund_order`` by lines (units of a line, several lines,
                the shipping), answered, timed out or lost like ``refund``;
                ``retry_lines`` resumes the pending one under its own keys
  settle_*      a PENDING claim settled by reconciliation (``book_share``),
                by the provider's webhook (``record_refund`` with no attempt)
                or by staff ("Record refund outcome")
  decline       a PENDING claim declined, by reconciliation or by staff
  dashboard     a refund nobody claimed (``record_refund``)
  reversal      the provider reports a booked refund failed
  chargeback    a lost dispute, and later the staff decision on its goods
  credits       ``create_pending_credits``

Then every claim still PENDING is resolved, the periodic allocation runs,
every chargeback still open is decided (goods returned or kept, at random,
before or after the receipt), the receipt is issued if it never was, and the
credits are created. An independent oracle (``Oracle``) replays the order's
ledger in time order and says what the books should hold. The invariants:

1. credits never exceed the receipt, per VAT rate, at every step;
2. at rest the receipt, the credits, the money no credit could cover
   (``uncovered``) and the receipt left short of goods the customer kept
   (``understated``) each equal the oracle's own figure;
3. a receipt is net of exactly the goods part of the refunds before it;
4. nothing is booked, credited or allocated twice: at most one live credit
   per refund source (a claim and the refund it made count as one), at most
   one settlement credit, no chargeback credited twice or credited without
   its goods back, no refund reference booked twice, no refund linked to two
   claims or allocated both through its claim and itself;
5. at rest no receipt is deferred and no source (claim or chargeback) is
   undecided;
6. a refund by lines is credited at exactly the rates of its own lines, which
   the oracle takes from the lines asked for (each item's VAT rate, the
   order's shipping rates), never from the rows the code wrote; and no line
   is held for more than its value (price x units less its discount);
7. a refund by lines is worth what the oracle prices it at: price x units
   less the line's discount allocation, priced cumulatively (the first k
   units are worth gross x k / n, half up, the last taking the rest), the
   shipping once; the allocation rows of a request (room plus loyalty
   points) add up to exactly that;
8. a line has had back exactly the units the oracle asked for in requests
   that hold in full, whatever was declined before them, so no unit of theirs
   is offered for refund again (points included: value back, though no
   credit);
9. there is a receipt exactly when the store kept something of what was paid
   for the sale;
10. once everything paid is back, the books agree with the money that came in
   and went out, by a second oracle that knows no rule at all (``money``; orders
   that lost money or closed unpaid are drawn in ``test_money``).

The oracle encodes the product rules of ``docs/order/index.md`` §7 from
first principles, never through the code's formulas (see ``Oracle``). The
exemptions it keeps are each a documented rule: a claim that only answered
another claim's refund moved no money; a reversal after a credit was issued
leaves the credit standing. There are no others.

Shapes that fail before the round-7 code fix (a lost dispute still open, or
decided after a refund, is read as taking money from the duplicate payment):
a chargeback, a duplicate payment, a refund of it, and a receipt, with no
decision before the refund (seeds 21 and more).

Also failing before it: a refund nobody claimed, judged while a claim for
goods is still in flight, which took the claim's whole amount out of the
excess (netted from what the ledger holds, but not from what the order is
still for): a claim, a duplicate payment, a dashboard refund of it, then the
claim settles (seeds 539, 697, 1013, 1783, 1990). A claim holds only the
duplicate part it was judged to take when it was made.

``CREDIT_INVARIANT_SEEDS=0-999`` (or ``4,9,20-30``) runs more seeds than the
committed list; a failing seed is shrunk to a minimal event sequence before it
is reported.
"""

from __future__ import annotations

import pytest

from tests.integration.order.credit_allocation.events import invariant_seeds
from tests.integration.order.credit_allocation.sequences import run_seed
from tests.integration.order.credit_allocation.support import CENT

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

#: Fewer than the others: the rules differ by a cent alone.
CENT_OFF_SEEDS = "30-39"


@pytest.mark.parametrize("seed", invariant_seeds())
def test_credit_invariants(seed):
    failure = run_seed(seed)
    assert failure is None, failure


@pytest.mark.parametrize("off", [CENT, -CENT], ids=["over", "short"])
@pytest.mark.parametrize("seed", invariant_seeds(CENT_OFF_SEEDS))
def test_credit_invariants_of_an_order_captured_a_cent_off(seed, off):
    """The receipt holds nothing of a cent captured above the price: it goes
    back first, as the rest of a duplicate payment does. A cent that was never
    captured is on the receipt, and nobody can be paid it back."""
    failure = run_seed(seed, over=off)
    assert failure is None, failure
