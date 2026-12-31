"""The random events of ``test_invariants`` applied through the real service
and ledger paths, with the checks made after each.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from unittest import mock

import stripe
from django.db.models import F, Q
from django.utils import timezone

from order.accounting.chargebacks import (
    ChargebackDecisionError,
    decide_chargebacks,
)
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_documents import create_pending_credits
from order.accounting.taxation import ChargeKind, order_vat_lines
from order.enum.payment_transaction import PaymentTransactionKind
from order.exceptions import PaymentError
from order.models import (
    ChargebackDecision,
    CreditAllocation,
    Invoice,
    Order,
    OrderItem,
    PaymentTransaction,
    RetailCredit,
)
from order.models.invoice import MyDataStatus
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_ledger import (
    PaymentLedger,
)
from order.payments.stored_value import StoredValues
from order.refunds import refund_reconciliation
from order.refunds.booking import RefundBooking
from order.refunds.refund_lines import (
    NO_UNITS,
    held_shipping,
    paid_units,
    pending_request,
)
from order.refunds.service import RefundService
from order.tasks.mydata import (
    send_invoice_to_mydata,
)
from order.tasks.periodic import allocate_credit_sources
from order.tasks.receipts import (
    generate_order_invoice,
)
from tests.integration.order.credit_allocation.events import build_order, gen
from tests.integration.order.credit_allocation.money import (
    wrong_with_the_money,
)
from tests.integration.order.credit_allocation.oracle import Oracle
from tests.integration.order.credit_allocation.support import (
    CENT,
    ZERO,
    as_money,
    fraction_of,
    next_ref,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    mark_shipped,
)
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories import UserAccountFactory


class State:
    def __init__(
        self, lines, points, gift, shipping, fake, staff, *, over=ZERO
    ):
        self.fake = fake
        self.staff = staff
        self.shipping = shipping
        self.order = build_order(lines, points, gift, shipping)
        goods = sum((Decimal(g) for _r, g, _u in lines), ZERO) + shipping
        #: The provider's money the order is for, and what the receipt holds.
        self.total = goods - points - gift
        self.receipt_sale = goods - points
        #: lines-refund attempt pk -> the VAT rates its lines asked for
        self.line_rates: dict[int, set[Decimal]] = {}
        #: request id -> units asked per order line pk, whether the shipping,
        #: and whether the oracle could price it in full when it was made
        #: (a request planned while an earlier one held only part of a line
        #: is worth the remainder: what it holds is a value, not its units)
        self.requests: dict[object, tuple[dict[int, int], bool, bool]] = {}
        assert self.order.calculate_order_total_amount().amount == self.total
        # What the provider captured above it (or below), in the first payment.
        PaymentTransaction.objects.filter(order=self.order).update(
            amount=F("amount") + over
        )
        self.oracle = Oracle(self.order, self.total, self.receipt_sale)
        self.shipped = False
        self.log: list[str] = []
        self.viol: list[tuple[str, str]] = []
        #: refund reference -> per reversal, in order: did a live credit
        #: for that refund exist when it was reversed (it then stands)
        self.stands: dict[str, list[bool]] = {}
        self.receipt_checked = False

    # -- helpers -----------------------------------------------------------
    def o(self) -> Order:
        self.order.refresh_from_db()
        return self.order

    def charges(self):
        return list(
            PaymentTransaction.objects.filter(
                order=self.order, kind=PaymentTransactionKind.CHARGE
            ).order_by("id")
        )

    def live_credits(self):
        return RetailCredit.objects.filter(order=self.order).exclude(
            mydata_status=MyDataStatus.CANCELED
        )

    def reserved_on(self, charge):
        """What PENDING refund attempts hold back from one payment."""
        return sum(
            (a.amount.amount for a in charge.refund_attempts.live()),
            Decimal(0),
        )

    def live(self):
        return list(
            RefundAttempt.objects.live()
            .filter(order=self.order, kind=RefundAttemptKind.PROVIDER)
            .order_by("id")
        )

    # -- events ------------------------------------------------------------
    def do(self, ev, a, b):
        order = self.o()
        if ev == "dup":
            amt = fraction_of(self.total, a)
            LedgerEntries.record_charge(
                order,
                amount=as_money(amt),
                provider="stripe",
                reference=f"pi_dup_{next(next_ref)}",
            )
            self.log.append(f"dup {amt}")
        elif ev == "receipt":
            self.issue_receipt()
        elif ev in ("refund", "refund_timeout", "refund_lost", "refund_full"):
            avail = PaymentLedger.refundable_value(order)
            amt = None if ev == "refund_full" else fraction_of(avail, a)
            if amt is not None and amt <= 0:
                self.log.append(f"{ev} skipped (nothing refundable)")
                return
            self.fake.fail_with = (
                stripe.APIConnectionError("x")
                if ev == "refund_timeout"
                else None
            )
            self.fake.lose_answer = ev == "refund_lost"
            try:
                try:
                    res = RefundService.refund_order(
                        order, amount=None if amt is None else as_money(amt)
                    )
                finally:
                    self.fake.fail_with = None
                    self.fake.lose_answer = False
                assert res.stored is not None
                self.log.append(
                    f"{ev} {amt} -> refunded {res.refunded.amount}"
                    f" stored {res.stored.amount}"
                    f" declined={bool(res.declined)}"
                )
            except PaymentError as e:
                self.log.append(f"{ev} {amt} REFUSED: {e}")
        elif ev in ("lines", "lines_timeout", "lines_lost", "retry_lines"):
            self.refund_lines(order, ev, a, b)
        elif ev in ("settle_rec", "settle_wh", "settle_staff", "decline"):
            live = self.live()
            if ev == "settle_staff":
                live = [x for x in live if self.stripe_refund(x) is not None]
            if not live:
                self.log.append(f"{ev} skipped (no claim)")
                return
            self.resolve(live[int(a * len(live)) % len(live)], ev)
        elif ev == "decline_staff":
            live = [x for x in self.live() if self.stripe_refund(x) is None]
            if not live:
                self.log.append("decline_staff skipped (no claim)")
                return
            self.resolve(live[int(a * len(live)) % len(live)], ev)
        elif ev == "dashboard":
            options = [
                (c, PaymentLedger.left_on(c) - self.reserved_on(c))
                for c in self.charges()
            ]
            options = [(c, left) for c, left in options if left > 0]
            if not options:
                self.log.append("dashboard skipped")
                return
            c, left = options[int(b * len(options)) % len(options)]
            amt = fraction_of(left, a)
            RefundBooking.book_refund(
                order,
                charge=c,
                amount=as_money(amt),
                reference=f"re_dash_{next(next_ref)}",
            )
            self.log.append(f"dashboard {amt} on {c.provider_reference}")
        elif ev == "reversal":
            reversed_refs = set(
                PaymentTransaction.objects.filter(
                    order=order, kind=PaymentTransactionKind.REFUND_REVERSAL
                ).values_list("provider_reference", flat=True)
            )
            rows = [
                r
                for r in PaymentTransaction.objects.filter(
                    order=order, kind=PaymentTransactionKind.REFUND
                ).order_by("id")
                if r.provider_reference not in reversed_refs
            ]
            if not rows:
                self.log.append("reversal skipped")
                return
            r = rows[int(b * len(rows)) % len(rows)]
            amt = (
                Decimal(r.amount.amount)
                if a < 0.5
                else fraction_of(Decimal(r.amount.amount), a)
            )
            had_credit = (
                self.live_credits()
                .filter(Q(refund=r) | Q(refund_attempt__refund=r))
                .exists()
            )
            self.stands.setdefault(r.provider_reference, []).append(had_credit)
            RefundBooking.book_refund_reversal(
                order,
                charge=r.charge,
                amount=as_money(amt),
                reference=r.provider_reference,
            )
            self.log.append(
                f"reversal {amt} of {r.provider_reference} "
                f"({r.amount.amount}){' AFTER CREDIT' if had_credit else ''}"
            )
        elif ev == "chargeback":
            options = [
                (c, PaymentLedger.left_on(c) - self.reserved_on(c))
                for c in self.charges()
            ]
            options = [(c, left) for c, left in options if left > 0]
            if not options:
                self.log.append("chargeback skipped")
                return
            c, left = options[int(b * len(options)) % len(options)]
            # A lost dispute mostly takes the whole payment.
            amt = left if a < 0.5 else fraction_of(left, a)
            LedgerEntries.record_chargeback(
                order,
                charge=c,
                amount=as_money(amt),
                reference=f"dp_{next(next_ref)}",
            )
            self.log.append(f"chargeback {amt} on {c.provider_reference}")
        elif ev == "decide":
            if not PaymentTransaction.objects.filter(
                order=order, kind=PaymentTransactionKind.CHARGEBACK
            ).exists():
                self.log.append("decide skipped (no chargeback)")
                return
            returned = a < 0.6
            try:
                decide_chargebacks(
                    order.id, goods_returned=returned, user=self.staff
                )
                self.log.append(f"decide goods_returned={returned}")
            except ChargebackDecisionError as e:
                self.log.append(f"decide REFUSED: {e}")
        elif ev == "credits":
            ids = create_pending_credits(order.id)
            self.log.append(f"credits created {len(ids)}")

    # -- refunds by lines: what the oracle expects ------------------------
    @staticmethod
    def line_gross(item) -> Decimal:
        """What a line is worth: price x units less its discount."""
        return Decimal(item.price.amount) * item.quantity - Decimal(
            item.discount_allocation.amount
        )

    @staticmethod
    def cumulative(gross: Decimal, quantity: int, units: int) -> Decimal:
        """The value of the first *units* of *quantity*: gross x k / n to
        the cent, half up; the last unit takes what is left."""
        if units >= quantity:
            return gross
        return (gross * units / quantity).quantize(CENT, rounding=ROUND_HALF_UP)

    def request_state(self, rid) -> str:
        """``full``: every share holds what it claimed; ``none``: every
        share was declined; ``mixed``: anything else (a share declined, a
        refund reversed, a stored share that returned less than it
        claimed), where what a line has had back is a value, not units."""
        atts = list(RefundAttempt.objects.filter(request_id=rid))
        declined = [a.status == RefundAttemptStatus.DECLINED for a in atts]
        if all(declined):
            return "none"
        if any(declined):
            return "mixed"
        reversed_refs = set(
            PaymentTransaction.objects.filter(
                order=self.order, kind=PaymentTransactionKind.REFUND_REVERSAL
            ).values_list("provider_reference", flat=True)
        )
        for att in atts:
            if att.refund_id and att.refund.provider_reference in reversed_refs:
                return "mixed"
            if (
                att.kind == RefundAttemptKind.STORED_VALUE
                and att.status == RefundAttemptStatus.SETTLED
                and StoredValues.stored_returned_by(self.order, att).amount
                < att.amount.amount
            ):
                return "mixed"
        return "full"

    def done(self, item_pk=None):
        """Units of a line (or, with no line, whether the shipping) already
        asked in requests that hold in full; ``None`` when a request that
        touches it holds only in part."""
        units, shipped = 0, False
        for rid, (asked, ship, priced) in self.requests.items():
            touches = ship if item_pk is None else item_pk in asked
            if not touches:
                continue
            state = self.request_state(rid)
            if state == "mixed" or not priced:
                return None
            if state == "full":
                if item_pk is None:
                    shipped = True
                else:
                    units += asked[item_pk]
        return shipped if item_pk is None else units

    def expect_lines(self, order, chosen, include):
        """The value the oracle puts on each line asked for and on the
        shipping (``None``: not knowable, a request holds only in part),
        and the VAT rates the request is credited at."""
        goods: dict[int, Decimal | None] = {}
        rates: set[Decimal] = set()
        for item, units in chosen:
            rates.add(Decimal(item.vat_rate))
            done = self.done(item.pk)
            if done is None:
                goods[item.pk] = None
                continue
            gross = self.line_gross(item)
            goods[item.pk] = self.cumulative(
                gross, item.quantity, done + units
            ) - self.cumulative(gross, item.quantity, done)
        shipping = None
        if include:
            rates |= {
                line.rate
                for line in order_vat_lines(order)
                if line.kind == ChargeKind.SHIPPING
            }
            if self.done() is False:
                shipping = self.shipping
        return goods, shipping, rates

    def refund_lines(self, order, ev, a, b):
        """A refund by lines: one or two lines with some of their units, and
        the shipping now and then; or the retry of the pending one."""
        self.fake.fail_with = (
            stripe.APIConnectionError("x") if ev == "lines_timeout" else None
        )
        self.fake.lose_answer = ev == "lines_lost"
        before = set(
            RefundAttempt.objects.filter(order=order).values_list(
                "pk", flat=True
            )
        )
        self.asked = None
        try:
            self._refund_lines(order, ev, a, b)
        finally:
            self.fake.fail_with = None
            self.fake.lose_answer = False
            new = list(
                RefundAttempt.objects.filter(
                    order=order, request_id__isnull=False
                ).exclude(pk__in=before)
            )
            if new and self.asked is not None:
                self.check_request(new, *self.asked)

    def check_request(self, new, chosen, include, expected):
        goods, shipping, rates = expected
        rid = new[0].request_id
        priced = all(v is not None for v in goods.values()) and (
            not include or shipping is not None
        )
        self.requests[rid] = ({i.pk: u for i, u in chosen}, include, priced)
        for att in new:
            self.line_rates[att.pk] = rates
        rows = CreditAllocation.objects.filter(refund_attempt__in=new)
        for item, _units in chosen:
            want = goods[item.pk]
            got = sum(
                (
                    Decimal(r.amount.amount) + r.points
                    for r in rows
                    if r.item_id == item.pk
                ),
                ZERO,
            )
            if want is not None and got != want:
                said = f"line {item.pk} priced {got}, the oracle says {want}"
                self.viol.append(("inv7", said))
        if include:
            got = sum(
                (
                    Decimal(r.amount.amount) + r.points
                    for r in rows
                    if r.kind == ChargeKind.SHIPPING
                ),
                ZERO,
            )
            if shipping is not None and got != shipping:
                said = f"shipping priced {got}, the oracle says {shipping}"
                self.viol.append(("inv7", said))

    def _refund_lines(self, order, ev, a, b):
        try:
            if ev == "retry_lines":
                pending = pending_request(order)
                if pending is None:
                    self.log.append("retry_lines skipped (none pending)")
                    return
                RefundService.refund_order(
                    order, retry_request_id=pending.request_id
                )
                self.log.append(f"retry_lines {pending.request_id}")
                return
            units = paid_units(order)
            options = []
            for item in OrderItem.objects.filter(order=order).order_by("pk"):
                left = item.quantity - units.get(item.pk, NO_UNITS).total
                if left > 0:
                    options.append((item, left))
            shipping = (
                self.shipping > 0
                and self.shipping - sum(held_shipping(order).values()) > 0
            )
            if not options and not shipping:
                self.log.append(f"{ev} skipped (nothing left)")
                return
            chosen = []
            if options:
                first = int(b * len(options)) % len(options)
                picks = [first]
                if len(options) > 1 and a > 0.7:
                    picks.append((first + 1) % len(options))
                for i in picks:
                    item, left = options[i]
                    chosen.append((item, 1 + int(a * 100) % left))
            include = shipping and (not chosen or a > 0.5)
            self.asked = (
                chosen,
                include,
                self.expect_lines(order, chosen, include),
            )
            res = RefundService.refund_order(
                order, lines=chosen, include_shipping=include
            )
            assert res.stored is not None
            self.log.append(
                f"{ev} {[(i.pk, u) for i, u in chosen]}"
                f"{' +shipping' if include else ''} -> refunded "
                f"{res.refunded.amount} stored {res.stored.amount}"
                f" declined={bool(res.declined)}"
            )
        except PaymentError as e:
            self.log.append(f"{ev} REFUSED: {e}")

    def looked_up(self, att):
        """The automatic lookup asked the provider about *att* and could
        not decide: staff may record its outcome from now on."""
        RefundAttempt.objects.filter(pk=att.pk).update(
            looked_up_at=timezone.now()
        )
        att.refresh_from_db()

    def stripe_refund(self, att):
        """The refund Stripe made for a claim whose answer was lost."""
        entry = self.fake._by_key.get(att.provider_key)
        return entry[1] if entry else None

    def resolve(self, att, how):
        order = self.o()
        if how == "settle_rec":
            RefundBooking.book_share(
                order, att, att.amount, f"re_rec_{next(next_ref)}", att.reason
            )
        elif how == "settle_wh":
            RefundBooking.book_refund(
                order,
                charge=att.charge,
                amount=att.amount,
                reference=f"re_wh_{next(next_ref)}",
            )
        elif how == "settle_staff":
            made = self.stripe_refund(att)
            self.looked_up(att)
            with mock.patch(
                "order.models.refund_attempt.reconcile_after",
                return_value=timedelta(0),
            ):
                refund_reconciliation.record_outcome(
                    att, user=self.staff, settled=True, reference=made.id
                )
        elif how == "decline_staff":
            self.looked_up(att)
            with mock.patch(
                "order.models.refund_attempt.reconcile_after",
                return_value=timedelta(0),
            ):
                refund_reconciliation.record_outcome(
                    att, user=self.staff, settled=False
                )
        else:
            refund_reconciliation._decline(att, "probe decline")
        self.log.append(f"{how} claim#{att.pk} {att.amount.amount}")

    def issue_receipt(self):
        order = self.o()
        if not self.shipped:
            mark_shipped(order)
            self.shipped = True
        had = Invoice.objects.filter(order=order).exists()
        generate_order_invoice(order.id)
        inv = Invoice.objects.filter(order=order).first()
        if inv is not None and inv.mydata_status != MyDataStatus.CONFIRMED:
            send_invoice_to_mydata(order.id)
            inv.refresh_from_db()
        flag = bool((self.o().metadata or {}).get("receipt_deferred"))
        self.log.append(
            f"receipt -> {'exists' if had else ''} "
            f"{inv.total.amount if inv else None} deferred={flag}"
        )
        if inv is not None and not had and not self.receipt_checked:
            self.receipt_checked = True
            kept = self.oracle.replay(None, self.stands).kept
            if kept <= 0:
                said = f"receipt {inv.total.amount}, and the store kept nothing"
                self.viol.append(("inv9", said))
            expect = self.oracle.replay(inv.created_at, self.stands).receipt
            if Decimal(inv.total.amount) != expect:
                said = (
                    f"receipt {inv.total.amount} != sale {self.receipt_sale}"
                    f" - goods before it {self.receipt_sale - expect}"
                )
                self.viol.append(("inv3", said))

    # -- invariants --------------------------------------------------------
    def credited(self) -> dict[Decimal, Decimal]:
        got: dict[Decimal, Decimal] = {}
        for c in RetailCredit.objects.filter(order=self.order).exclude(
            mydata_status=MyDataStatus.CANCELED
        ):
            for r in c.vat_breakdown:
                rate = Decimal(r["rate"])
                got[rate] = got.get(rate, ZERO) + Decimal(r["gross"])
        return got

    def check_always(self, where):
        order = self.o()
        inv = Invoice.objects.filter(order=order).first()
        got = self.credited()
        if inv is not None:
            rec = {
                Decimal(r["rate"]): Decimal(r["gross"])
                for r in inv.vat_breakdown
            }
            for rate, g in got.items():
                if g > rec.get(rate, ZERO):
                    self.viol.append(
                        ("inv1", f"{where}: rate {rate} credited {g} > {rec}")
                    )
        elif got:
            self.viol.append(("inv1", f"{where}: credit without receipt"))
        # Invariant 4: a source is credited, booked and allocated once.
        issued = self.live_credits()
        by_source = Counter()
        for c in issued.select_related("refund_attempt"):
            if c.reason == "SETTLEMENT":
                by_source["settlement"] += 1
            elif c.chargeback_id:
                by_source[("chargeback", c.chargeback_id)] += 1
            elif c.refund_id:
                by_source[("refund", c.refund_id)] += 1
            elif c.refund_attempt_id:
                att = c.refund_attempt
                by_source[
                    ("refund", att.refund_id)
                    if att.refund_id
                    else ("attempt", att.pk)
                ] += 1
        for source, n in by_source.items():
            if n > 1:
                self.viol.append(
                    ("inv4", f"{where}: {source} credited {n} times")
                )
        for c in issued.filter(chargeback__isnull=False):
            decision = ChargebackDecision.objects.filter(
                chargeback_id=c.chargeback_id
            ).first()
            if decision is None or not decision.goods_returned:
                self.viol.append(
                    ("inv4", f"{where}: a chargeback credited, goods not back")
                )
        booked = Counter(
            PaymentTransaction.objects.filter(
                order=order, kind=PaymentTransactionKind.REFUND
            ).values_list("provider_reference", flat=True)
        )
        for reference, n in booked.items():
            if n > 1:
                self.viol.append(
                    ("inv4", f"{where}: refund {reference} booked {n} times")
                )
        refs = list(
            RefundAttempt.objects.filter(
                order=order, refund__isnull=False
            ).values_list("refund_id", flat=True)
        )
        if len(refs) != len(set(refs)):
            self.viol.append(("inv4", f"{where}: a refund linked twice"))
        for ch in self.charges():
            if PaymentLedger.left_on(ch) < 0:
                self.viol.append(("inv4", f"{where}: charge over-refunded"))
        for c in issued.select_related("refund_attempt"):
            att = c.refund_attempt or (
                RefundAttempt.objects.filter(refund_id=c.refund_id).first()
                if c.refund_id
                else None
            )
            if att is None or att.pk not in self.line_rates:
                continue
            rates = {Decimal(r["rate"]) for r in c.vat_breakdown}
            if not rates <= self.line_rates[att.pk]:
                own = self.line_rates[att.pk]
                said = f"{where}: credit for lines at {own} carries {rates}"
                self.viol.append(("inv6", said))
        units = paid_units(order)
        items = {i.pk: i for i in OrderItem.objects.filter(order=order)}
        for pk, paid in units.items():
            worth = self.line_gross(items[pk])
            if paid.held > worth:
                said = f"{where}: line {pk} held {paid.held} > {worth}"
                self.viol.append(("inv6", said))
        # Requests that hold in full have paid for exactly the units they
        # asked for, however many were declined before them (points
        # included), so a line is offered for the rest and no more.
        for pk, item in items.items():
            asked = self.done(pk)
            if asked is None or self.line_gross(item) <= 0:
                continue
            paid = units.get(pk, NO_UNITS).total
            if paid != asked:
                said = f"{where}: line {pk} asked {asked}, {paid} counted"
                self.viol.append(("inv8", said))
        for att in RefundAttempt.objects.filter(order=order):
            if (
                CreditAllocation.objects.filter(refund_attempt=att).exists()
                and att.refund_id
                and CreditAllocation.objects.filter(refund=att.refund).exists()
            ):
                self.viol.append(
                    ("inv4", f"{where}: attempt and its refund both allocated")
                )

    def finish(self, final):
        fi = iter(final)
        for att in self.live():
            r = next(fi, 0.5)
            how = (
                "settle_rec"
                if r < 0.4
                else "settle_wh"
                if r < 0.6
                else "decline"
            )
            if self.stripe_refund(att) is not None:
                how = "settle_staff"  # Stripe made it: never decline it
            self.resolve(att, how)
            self.check_always(f"final-{how}")
        allocate_credit_sources()
        order = self.o()
        decide_before_receipt = next(fi, 0.5) < 0.5
        returned = next(fi, 0.5) < 0.6
        if decide_before_receipt:
            self.decide_all(returned)
        if not Invoice.objects.filter(order=order).exists():
            self.issue_receipt()
        if not decide_before_receipt:
            self.decide_all(returned)
        allocate_credit_sources()
        create_pending_credits(order.id)
        self.check_always("final")
        order = self.o()
        if (order.metadata or {}).get("receipt_deferred"):
            self.viol.append(("inv5", "still deferred after everything"))
        if credit_allocation.undecided(order):
            self.viol.append(("inv5", "a source is still undecided"))
        if self.undecided_chargebacks():
            self.viol.append(("inv5", "a chargeback is still undecided"))
        inv = Invoice.objects.filter(order=order).first()
        kept = self.oracle.replay(None, self.stands).kept
        if inv is None and kept > 0:
            self.viol.append(("inv9", f"no receipt, and the store kept {kept}"))
        receipt = Decimal(inv.total.amount) if inv else ZERO
        rows = CreditAllocation.objects.filter(order=order)
        got = {
            "receipt": receipt,
            "credited": sum(self.credited().values(), ZERO),
            "uncovered": sum((r.uncovered for r in rows if r.moved_at), ZERO),
            "understated": sum((r.understated for r in rows), ZERO),
        }
        want = self.oracle.replay(inv.created_at if inv else None, self.stands)
        expected = {
            "receipt": want.receipt or ZERO,
            "credited": want.credited,
            "uncovered": want.uncovered,
            "understated": want.understated,
        }
        if got != expected:
            self.viol.append(("inv2", f"code {got} != oracle {expected}"))
        for wrong in wrong_with_the_money(order, self.receipt_sale):
            self.viol.append(("inv10", wrong))

    def undecided_chargebacks(self):
        return PaymentTransaction.objects.filter(
            order=self.order,
            kind=PaymentTransactionKind.CHARGEBACK,
            decision__isnull=True,
        )

    def decide_all(self, returned: bool):
        """Staff decide every chargeback still open (a decision that took
        the goods back cannot be flipped once the receipt exists)."""
        if not self.undecided_chargebacks().exists():
            return
        for answer in (returned, True):
            try:
                decide_chargebacks(
                    self.order.id, goods_returned=answer, user=self.staff
                )
            except ChargebackDecisionError:
                continue
            self.log.append(f"final decide goods_returned={answer}")
            return


def run(lines, points, gift, shipping, seq, final, fake, staff, *, over):
    st = State(lines, points, gift, shipping, fake, staff, over=over)
    for ev, a, b in seq:
        st.do(ev, a, b)
        st.check_always(ev)
    st.finish(final)
    return st


def kinds(st) -> set[str]:
    return {k for k, _ in st.viol}


def run_seed(seed: int, *, over=ZERO):
    lines, points, gift, shipping, seq, final = gen(seed)
    staff = UserAccountFactory(is_staff=True, is_superuser=True)
    with (
        mydata_enabled(auto_submit=False),
        FakeAade(),
        FakeStripeRefunds() as fake,
    ):
        st = run(
            lines, points, gift, shipping, seq, final, fake, staff, over=over
        )
        if not st.viol:
            return None
        target = kinds(st)
        best_seq, best = seq, st
        changed = True
        while changed:
            changed = False
            for i in range(len(best_seq)):
                cand = best_seq[:i] + best_seq[i + 1 :]
                c = run(
                    lines,
                    points,
                    gift,
                    shipping,
                    cand,
                    final,
                    fake,
                    staff,
                    over=over,
                )
                if kinds(c) & target:
                    best_seq, best = cand, c
                    changed = True
                    break
    return (
        f"seed {seed}: lines {lines} points {points} gift {gift} "
        f"shipping {shipping} captured {over:+}\n"
        f"violations: {st.viol}\nminimal events: {best_seq}\n"
        "log:\n  " + "\n  ".join(best.log) + f"\nviolations there: {best.viol}"
    )
