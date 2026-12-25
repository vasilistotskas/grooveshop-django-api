"""What should happen to the money of a gift card purchase of 50: a model of
its own, written from the table of ``docs/order/withdrawal.md`` §7.6 and not
from the code, and random event sequences that are possible in it.

``tests/integration/giftcard/test_withdrawal_sequences.py`` plays each
sequence through the real code and compares after every event.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

PRICE = 50
AMOUNTS = (5, 10, 20, 25, 30, 50)

type Event = str | tuple[str, int]


@dataclass(slots=True)
class Refund:
    amount: int
    after_statement: bool
    failed: bool = False


@dataclass(slots=True)
class Money:
    used: int = 0
    #: What the last order took and has not returned.
    returnable: int = 0
    #: Staff's additions less their removals.
    adjusted: int = 0
    refunds: list[Refund] = field(default_factory=list)
    by_staff: int = 0
    balance: int = PRICE
    #: What the standing statement took off the card.
    taken: int = 0
    expired: bool = False
    #: The card was voided and the purchase cancelled.
    voided: bool = False
    dispute: str = ""
    statement: str | None = None
    lost: int = 0
    mails: list[tuple[str, int | None]] = field(default_factory=list)

    # ── what follows from the records ──────────────────────────────

    @property
    def stands(self) -> bool:
        return self.statement in {"SUBMITTED", "REFUNDED"}

    @property
    def blocked(self) -> bool:
        return self.stands or self.voided

    @property
    def refunded(self) -> int:
        return sum(r.amount for r in self.refunds if not r.failed)

    @property
    def since(self) -> int:
        return self.by_staff + sum(
            r.amount for r in self.refunds if r.after_statement and not r.failed
        )

    @property
    def owed(self) -> int:
        if self.voided:
            return 0
        before = self.refunded + self.by_staff - self.since
        gone = max(before, -self.adjusted, 0) + self.since
        return max(0, PRICE - self.used - gone)

    @property
    def offered(self) -> int | None:
        return None if self.blocked or self.owed == 0 else self.owed

    @property
    def awaited(self) -> int:
        """What the store knows it has to pay and has not."""
        if self.stands and not self.voided:
            return self.owed
        if self.voided and self.dispute != "LOST":
            return PRICE - self.refunded
        return 0

    # ── what an event does ─────────────────────────────────────────

    def _ask(self) -> None:
        hold = ", on hold" if self.dispute == "OPEN" else ""
        self.mails.append((f"store{hold}", self.owed))

    def _empty(self) -> None:
        if self.stands:
            self.taken += self.balance
        self.balance = 0

    def _settle(self) -> None:
        """After money moved: the loss, and the statement it answers."""
        reversed_ = self.dispute == "LOST" or self.refunded >= PRICE
        if reversed_ and not self.voided:
            self._empty()
            self.voided = True
        lost = self.used + self.by_staff if reversed_ else 0
        if lost > self.lost:
            self.mails.append(("loss", lost))
        self.lost = lost
        if self.statement == "SUBMITTED" and self.owed == 0:
            self._empty()
            self.statement = "REFUNDED"
        elif self.statement == "REFUNDED" and self.owed > 0:
            self.statement = "SUBMITTED"
            self._ask()

    def spend(self, amount: int) -> None:
        self.used += amount
        self.balance -= amount
        self.returnable = amount

    def order_returned(self) -> None:
        self.used -= self.returnable
        self.balance += self.returnable
        self.returnable = 0
        self.expired = False
        self._settle()

    def staff_adjusts(self, amount: int) -> None:
        self.adjusted += amount
        self.balance += amount

    def expires(self) -> None:
        self.expired = True
        if self.dispute != "OPEN":  # on hold, nothing is taken off it
            self.balance = 0

    def withdraw(self) -> None:
        self.mails.append(("buyer", self.owed))
        self._ask()
        self.statement = "SUBMITTED"
        self.taken = 0
        for refund in self.refunds:
            refund.after_statement = False

    def reject(self) -> None:
        if self.since == 0:
            self.statement = "REJECTED"
            self.balance += self.taken
            self.taken = 0

    def staff_paid(self) -> None:
        self.by_staff += self.owed
        self._empty()
        self.statement = "REFUNDED"

    def provider_refunds(self, amount: int) -> None:
        self.refunds.append(Refund(amount, after_statement=self.stands))
        self._settle()

    def refund_fails(self, index: int) -> None:
        refund = self.refunds[index]
        refund.failed = True
        if self.dispute == "LOST":
            self.mails.append(("failed, dispute lost", refund.amount))
            return
        if self.stands:
            self.voided = False
        self._settle()
        if self.dispute == "OPEN":
            told = "failed, on hold"
        else:
            told = "failed, voided" if self.voided else "refund failed"
        self.mails.append((told, refund.amount))

    def dispute_opened(self) -> None:
        if self.dispute:
            return  # a late or repeated notice
        self.dispute = "OPEN"
        self.mails.append(
            ("dispute, on hold", self.awaited)
            if self.awaited
            else ("dispute", None)
        )

    def dispute_lost(self) -> None:
        self.dispute = "LOST"
        self._settle()

    def dispute_won(self) -> None:
        self.dispute = "WON"
        if self.awaited and self.stands:
            self._ask()
        elif self.awaited:
            self.mails.append(("pay", self.awaited))

    # ── what can happen next ───────────────────────────────────────

    def possible(self) -> list[Event]:
        events: list[Event] = ["dispute_opened"]
        spendable = (
            not self.blocked and not self.expired and self.dispute != "OPEN"
        )
        if spendable:
            events += [("spend", a) for a in AMOUNTS if a <= self.balance]
        if self.returnable:
            events += ["order_returned"] * 3
        if not self.blocked:
            events += [
                ("staff_adjusts", a)
                for a in (-20, -10, 10)
                if self.balance + a >= 0 and not self.expired
            ]
            if self.balance and not self.expired:
                events.append("expires")
            if self.owed:
                events += ["withdraw"] * 8
        if self.statement == "SUBMITTED":
            events += ["staff_paid", "reject", "reject"]
        if self.dispute not in {"OPEN", "LOST"}:
            # A provider refuses to refund a payment in dispute.
            left = PRICE - self.refunded
            events += [("provider_refunds", a) for a in AMOUNTS if a <= left]
        events += [
            ("refund_fails", index)
            for index, refund in enumerate(self.refunds)
            if not refund.failed
            for _weight in range(3)
        ]
        if self.dispute == "OPEN":
            events += ["dispute_lost", "dispute_won"] * 2
        elif not self.dispute:
            events.append("dispute_lost")
        return events

    def apply(self, event: Event) -> None:
        if isinstance(event, str):
            getattr(self, event)()
        else:
            getattr(self, event[0])(event[1])


def sequence(seed: int, length: int) -> list[Event]:
    """*length* events, each possible after those before it."""
    rng = random.Random(seed)
    money = Money()
    events: list[Event] = []
    for _step in range(length):
        event = rng.choice(money.possible())
        money.apply(event)
        events.append(event)
    return events
