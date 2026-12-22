"""The VAT split of every credit, decided when the money is claimed.

See :mod:`order.models.credit_allocation` for the rule. This package is the
one writer of ``CreditAllocation`` rows and the one reader of the room that
is left on the receipt, one module per concern: ``room`` (what is left),
``pieces`` (a refund's parts per rate), ``records`` (the rows of one
source), ``allocation`` (deciding the sources nobody claimed),
``blockers`` (what waits, and what a person has to look at) and
``reversals``. Callers import a module of the package
(``from ... import room as credit_room``), never a name from the package.

* :func:`room.headroom` is a plain sum: the receipt's gross per rate (the
  order's VAT lines while there is no receipt), less the allocations of every source
  that was not declined and whose money moves at or after the receipt (an
  in-flight claim included), less the credit documents themselves. A source
  that has a credit is counted by the document's own VAT rows, never by its
  allocation.
* :func:`room.allocate_pro_rata` spreads an amount over that headroom, to the
  cent, capped to it; a claim that does not fit is refused by its caller
  before any money moves.
* A refund claim is allocated by ``RefundService._claim_refund`` when it is
  made: a bare amount pro rata over the headroom, a refund by lines (see
  :mod:`order.refunds.refund_lines`) as its own pieces, each at its line's rate,
  which must fit their rates (:func:`room.first_short_rate`). Every other
  source (a refund nobody claimed, a returned chargeback) is decided by
  :func:`allocation.allocate_order`, which every WRITE path calls first
  (the receipt, a claim, the credit documents, a booked refund, a decision)
  and the periodic task ``order.tasks.allocate_credit_sources`` runs for
  the rest; it reads the order's sources inside the order lock and decides
  them oldest first through :func:`allocation.allocate_source`. A read
  never allocates.
* A provider's reversal of a refund scales its allocation down
  (:func:`reversals.free_reversed`) unless a credit document was already issued.

Points owe no credit (they are a discount, the receipt does not hold their
value), so a refund's points share is never allocated; a gift card is
payment and is.

Everything here runs under the order's row lock (the callers hold it).
"""
