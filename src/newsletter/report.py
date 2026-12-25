"""What became of a campaign: whom it reached, and the orders that came from
its links.

The people are counted from the recipients' rows, which the provider's events
and the unsubscribe links write on, and from ``totals`` once retention has
deleted them. The orders are those whose visit came from the campaign's links,
as the order recorded it itself (``order.checkout.attribution``); the links are
the same for every recipient. Nothing here says who opened the mail or clicked:
that takes a pixel or a link of each reader's own, and their consent to it (law
3471/2006 art. 4(5); EDPB Guidelines 2/2023, paragraphs 47 to 52).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from django.db.models import Count, F, OuterRef, Q, QuerySet, Subquery, Sum
from django.db.models.functions import Coalesce
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from newsletter.models import CampaignRecipient, NewsletterCampaign
from order.accounting.taxation import ChargeKind
from order.models import Order

Status = CampaignRecipient.Status

#: Keys of the counts beside the states' own names.
DELIVERED = "DELIVERED"
UNSUBSCRIBED = "UNSUBSCRIBED"
#: The provider took the mail, whatever it reported after.
_TAKEN = (Status.SENT, Status.BOUNCED, Status.COMPLAINED)


def counts_of(campaign: NewsletterCampaign) -> dict[str, int]:
    """How many recipients are in each state, a skipped one by its reason
    (``SKIPPED:OPTED_OUT``), how many got it and how many left through it.

    One whose request was never answered, but whose mail the provider says
    arrived, was sent."""
    counts: dict[str, int] = {}
    delivered = unsubscribed = 0
    for status, reason, total, arrived, left in campaign.recipients.order_by(
        "status", "skip_reason"
    ).values_list(
        "status",
        "skip_reason",
        Count("pk"),
        Count("delivered_at"),
        Count("unsubscribed_at"),
    ):
        delivered += arrived
        unsubscribed += left
        if status in (Status.UNKNOWN, Status.PENDING) and arrived:
            counts[Status.SENT] = counts.get(Status.SENT, 0) + arrived
            total -= arrived
        key = f"{status}:{reason}" if reason else str(status)
        if total:
            counts[key] = counts.get(key, 0) + total
    if counts:
        counts |= {DELIVERED: delivered, UNSUBSCRIBED: unsubscribed}
    return counts


def with_results(
    campaigns: QuerySet[NewsletterCampaign],
) -> QuerySet[NewsletterCampaign]:
    """Annotate what the campaign list shows of each: ``result_sent``,
    ``result_delivered`` and ``result_orders``, in one query for any number of
    rows. The first two are 0 once the recipients are deleted: their
    ``totals`` say it then (:func:`report`)."""
    people = (
        CampaignRecipient.objects.filter(campaign=OuterRef("pk"))
        .order_by()
        .values("campaign")
    )
    bought = (
        Order.objects.purchased()
        .from_campaign(OuterRef("pk"))
        .order_by()
        .values("attribution__source")
        .annotate(found=Count("pk"))
        .values("found")
    )
    return campaigns.annotate(
        result_sent=Coalesce(
            Subquery(
                people.annotate(
                    found=Count(
                        "pk",
                        filter=Q(status__in=_TAKEN)
                        | Q(delivered_at__isnull=False),
                    )
                ).values("found")
            ),
            0,
        ),
        result_delivered=Coalesce(
            Subquery(
                people.annotate(found=Count("delivered_at")).values("found")
            ),
            0,
        ),
        result_orders=Coalesce(Subquery(bought), 0),
    )


@dataclass(frozen=True, slots=True)
class Report:
    recipients: int
    waiting: int
    #: The email provider took it.
    sent: int
    #: The recipient's own mail server took it. None, as ``unsubscribed``,
    #: for a campaign that does not count it (``counts_results``).
    delivered: int | None
    failed: int
    unknown: int
    bounced: int
    complained: int
    unsubscribed: int | None
    skipped: int
    #: Why, and how many, for each reason there is.
    skipped_by: list[tuple[StrOrPromise, int]] = field(default_factory=list)


def report(campaign: NewsletterCampaign) -> Report | None:
    """The people of a campaign that started; None for one that did not."""
    counts: Mapping[str, int] = campaign.totals or counts_of(campaign)
    if not counts:
        return None
    states = {
        key: count
        for key, count in counts.items()
        if key not in (DELIVERED, UNSUBSCRIBED)
    }
    counted = campaign.counts_results
    skipped_by = [
        (reason.label, states[f"{Status.SKIPPED}:{reason}"])
        for reason in CampaignRecipient.SkipReason
        if f"{Status.SKIPPED}:{reason}" in states
    ]
    return Report(
        recipients=sum(states.values()),
        waiting=states.get(Status.PENDING, 0),
        sent=sum(states.get(status, 0) for status in _TAKEN),
        delivered=counts.get(DELIVERED, 0) if counted else None,
        failed=states.get(Status.FAILED, 0),
        unknown=states.get(Status.UNKNOWN, 0),
        bounced=states.get(Status.BOUNCED, 0),
        complained=states.get(Status.COMPLAINED, 0),
        unsubscribed=counts.get(UNSUBSCRIBED, 0) if counted else None,
        skipped=sum(count for _reason, count in skipped_by),
        skipped_by=skipped_by,
    )


@dataclass(frozen=True, slots=True)
class Line:
    label: StrOrPromise
    #: None for what was not counted.
    count: int | None
    note: StrOrPromise = ""


def lines(found: Report) -> list[Line]:
    """The report as the campaign's page lists it: always what was sent and
    what came of it, and the rest where there is any."""
    waiting = Line(_("Waiting for their turn"), found.waiting)
    skipped = Line(
        _("Skipped"),
        found.skipped,
        ", ".join(f"{reason}: {count}" for reason, count in found.skipped_by),
    )
    failed = Line(
        _("Failed"),
        found.failed,
        _("The email provider refused the message."),
    )
    unknown = Line(
        _("Outcome unknown"),
        found.unknown,
        _("The email provider never answered. They are not written to again."),
    )
    not_counted = _("Not counted yet when this campaign was sent.")
    return [
        Line(_("Recipients"), found.recipients),
        *(line for line in (waiting,) if line.count),
        Line(_("Sent"), found.sent, _("The email provider took them.")),
        Line(
            _("Delivered"),
            found.delivered,
            _("The recipient's mail server took them.")
            if found.delivered is not None
            else not_counted,
        ),
        Line(_("Bounced"), found.bounced, _("These addresses do not exist.")),
        Line(_("Marked as spam"), found.complained),
        Line(
            _("Unsubscribed"),
            found.unsubscribed,
            _("Through the link in this campaign.")
            if found.unsubscribed is not None
            else not_counted,
        ),
        *(line for line in (skipped, failed, unknown) if line.count),
    ]


@dataclass(frozen=True, slots=True)
class CampaignOrders:
    count: int
    #: Their products, VAT included, after discounts, without shipping.
    value: Decimal


def orders(campaign: NewsletterCampaign) -> CampaignOrders:
    """The purchases whose visit came from the campaign's links
    (``OrderQuerySet.from_campaign``), as they stand now: one canceled or
    given back since is not among them."""
    goods = Q(vat_lines__kind=ChargeKind.GOODS)
    totals = (
        Order.objects.purchased()
        .from_campaign(campaign.pk)
        .aggregate(
            count=Count("pk", distinct=True),
            value=Coalesce(
                Sum(F("vat_lines__net") + F("vat_lines__vat"), filter=goods),
                Decimal(0),
            ),
        )
    )
    return CampaignOrders(count=totals["count"], value=totals["value"])
