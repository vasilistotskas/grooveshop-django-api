"""The part of a topic a campaign is for (``newsletter.part``): whom each
condition keeps, and that it never adds anybody."""

from __future__ import annotations

from datetime import timedelta
from itertools import combinations

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone, translation

from emails import optout
from emails.models import (
    EVERY_MARKETING_TYPE,
    MARKETING_WITHOUT_CONSENT,
    NEWSLETTER_BY_PURCHASES,
    EmailOptOut,
)
from newsletter import sending
from newsletter.audience import audience_of, check
from newsletter.models import CampaignRecipient, NewsletterCampaign
from newsletter.readiness import readiness
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderItemFactory
from order.models import Order
from product.factories.category import ProductCategoryFactory
from product.factories.product import ProductFactory
from product.models import ProductCategory
from tests.integration.newsletter.conftest import (
    campaign_of,
    order,
    started,
    subscriber,
)
from user.factories import UserAccountFactory
from user.factories.subscription import SubscriptionTopicFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


def line(placed: Order, category: ProductCategory, **fields):
    product = ProductFactory.create(
        category=category, num_images=0, num_reviews=0
    )
    return OrderItemFactory.create(
        order=placed, product=product, quantity=2, **fields
    )


def reached(topic, **part) -> set[str]:
    """Who gets a campaign on *topic* for *part*, by the name in their
    address."""
    campaign = campaign_of(topic, part=part)
    found = audience_of(campaign)
    rows = {row.pk: row for row in topic.subscribers.select_related("user")}
    return {
        rows[reader.subscription_id].recipient_email.split("@")[0]
        for reader in found.readers
    }


def test_with_no_condition_the_whole_topic_gets_it(topic):
    for name in ("ada", "bob"):
        subscriber(topic, f"{name}@example.test")

    found = audience_of(campaign_of(topic))

    assert reached(topic) == {"ada", "bob"}
    assert (found.topic_count, found.conditions) == (2, [])


def test_language_is_the_one_they_read(topic):
    subscriber(topic, "ada@example.test", language="en")
    subscriber(topic, "bob@example.test", language="")
    account = UserAccountFactory(email="eve@example.test", language_code="en")
    subscriber(topic, "", user=account, language="")

    assert reached(topic, language="en") == {"ada", "eve"}
    assert reached(topic, language="el") == {"bob"}


@pytest.mark.parametrize(
    ("status", "payment", "counts"),
    [
        (OrderStatus.PENDING, PaymentStatus.COMPLETED, True),
        (OrderStatus.DELIVERED, PaymentStatus.PENDING, True),
        (OrderStatus.COMPLETED, PaymentStatus.PARTIALLY_REFUNDED, True),
        (OrderStatus.PENDING, PaymentStatus.PENDING, False),
        (OrderStatus.CANCELED, PaymentStatus.COMPLETED, False),
        (OrderStatus.RETURNED, PaymentStatus.COMPLETED, False),
        (OrderStatus.COMPLETED, PaymentStatus.REFUNDED, False),
    ],
)
def test_only_an_order_that_stands_is_a_purchase(
    topic, status, payment, counts
):
    subscriber(topic, "ada@example.test")
    order("ada@example.test", status=status, payment_status=payment)

    assert reached(topic, bought=True) == ({"ada"} if counts else set())
    assert reached(topic, bought=False) == (set() if counts else {"ada"})


def test_a_wholesale_order_is_a_purchase(topic):
    subscriber(topic, "ada@example.test")
    order("ada@example.test", document_type=OrderDocumentTypeEnum.INVOICE)

    assert reached(topic, bought=True) == {"ada"}


def test_a_purchase_is_matched_by_mailbox_and_by_account(topic):
    # Bought as a guest, and opened an account later.
    later = UserAccountFactory(email="later@example.test")
    subscriber(topic, "", user=later)
    order("LATER@example.test")
    # Signed in, with another address written on the order.
    other = UserAccountFactory(email="account@example.test")
    subscriber(topic, "", user=other)
    order("written@example.test", user=other)
    # That address subscribed as a guest: it got the order's mail.
    subscriber(topic, "written@example.test")
    subscriber(topic, "never@example.test")

    assert reached(topic, bought=True) == {"later", "account", "written"}
    assert reached(topic, bought=False) == {"never"}


@pytest.mark.parametrize(
    ("refused", "turned_back_on"),
    [
        (MARKETING_WITHOUT_CONSENT, "cart.checkout_reminder"),
        # "Stop all marketing", and then subscribed to the newsletter again.
        (EVERY_MARKETING_TYPE, "newsletter.campaign"),
    ],
)
def test_whoever_refused_marketing_is_not_chosen_by_purchases(
    topic, refused, turned_back_on
):
    """Their newsletter goes on; being chosen by their orders is what they
    refused, "never bought" included (GDPR, article 21(2) and (3))."""
    category = ProductCategoryFactory.create(parent=None)
    for name in ("ada", "bob"):
        subscriber(topic, f"{name}@example.test")
        line(order(f"{name}@example.test"), category)
    for name in ("cat", "dan"):
        subscriber(topic, f"{name}@example.test")
    for name in ("Ada", "cat"):
        optout.opt_out(
            f"{name}@example.test",
            refused,
            source=EmailOptOut.Source.CHECKOUT,
        )
    # A type turned back on is that type's alone.
    EmailOptOut.objects.update(except_types=[turned_back_on])

    assert reached(topic) == {"ada", "bob", "cat", "dan"}
    assert reached(topic, language="el") == {"ada", "bob", "cat", "dan"}
    assert reached(topic, bought=False) == {"dan"}
    for part in (
        {"bought": True},
        {"last_from": "2026-01-01"},
        {"last_before": "2026-12-01"},
        {"category": category.pk},
    ):
        assert reached(topic, **part) == {"bob"}, part


@pytest.mark.parametrize(
    ("part", "left_out"),
    [({"bought": True}, True), ({"language": "el"}, False)],
)
@pytest.mark.parametrize(
    "refused", [MARKETING_WITHOUT_CONSENT, NEWSLETTER_BY_PURCHASES]
)
def test_a_refusal_after_send_holds_for_those_still_waiting(
    topic, sender, part, left_out, refused
):
    subscriber(topic, "ada@example.test")
    order("ada@example.test")
    campaign = started(topic, sender, part=part)
    optout.opt_out(
        "ada@example.test", refused, source=EmailOptOut.Source.CHECKOUT
    )
    [row] = campaign.recipients.all()

    checked = check(campaign, [row])

    assert checked.skipped == ({row.pk: "OPTED_OUT"} if left_out else {})
    assert list(checked.mailable) == ([] if left_out else [row.pk])


def test_whoever_objected_to_purchase_selection_alone_is_excluded(topic):
    category = ProductCategoryFactory.create(parent=None)
    for name in ("ada", "bob"):
        subscriber(topic, f"{name}@example.test")
        line(order(f"{name}@example.test"), category)
    for name in ("cat", "dan"):
        subscriber(topic, f"{name}@example.test")
    for name in ("ada", "cat"):
        optout.opt_out(
            f"{name}@example.test",
            NEWSLETTER_BY_PURCHASES,
            source=EmailOptOut.Source.STAFF,
        )

    assert reached(topic) == {"ada", "bob", "cat", "dan"}
    assert reached(topic, language="el") == {"ada", "bob", "cat", "dan"}
    assert reached(topic, bought=False) == {"dan"}
    for part in (
        {"bought": True},
        {"last_from": "2026-01-01"},
        {"last_before": "2026-12-01"},
        {"category": category.pk},
    ):
        assert reached(topic, **part) == {"bob"}, part


def test_lifting_purchase_selection_in_except_types_allows_choosing_again(
    topic,
):
    subscriber(topic, "ada@example.test")
    order("ada@example.test")
    optout.opt_out(
        "ada@example.test",
        MARKETING_WITHOUT_CONSENT,
        source=EmailOptOut.Source.CHECKOUT,
    )
    assert reached(topic, bought=True) == set()

    EmailOptOut.objects.filter(type_key=MARKETING_WITHOUT_CONSENT).update(
        except_types=[NEWSLETTER_BY_PURCHASES]
    )

    assert reached(topic, bought=True) == {"ada"}


def test_the_queries_do_not_grow_with_readers_or_orders(
    topic, django_assert_num_queries
):
    """Two plain reads of the orders for each condition: no comparison of
    every reader with every order in one."""
    campaign = campaign_of(topic, part={"bought": True})
    for number in range(4):
        subscriber(topic, f"r{number}@example.test")
        order(f"r{number}@example.test")

    with django_assert_num_queries(6):
        assert len(audience_of(campaign).readers) == 4


def test_an_address_on_two_rows_is_one_reader(topic):
    account = UserAccountFactory(email="ada@example.test")
    subscriber(topic, "Ada@example.test", language="en")
    subscriber(topic, "", user=account, language="el")
    order("ada@example.test")
    campaign = campaign_of(topic, part={"bought": True})

    found = audience_of(campaign)

    assert [each.count for each in found.conditions] == [1]
    assert (len(found.readers), found.topic_count) == (1, 1)
    # The account's row is the reader, so its guest row's language is not.
    assert reached(topic, language="en") == set()


def test_the_last_purchase_counts_in_the_stores_days(topic):
    for name in ("early", "both", "edge", "never"):
        subscriber(topic, f"{name}@example.test")
    order("early@example.test", on="2026-02-01")
    order("both@example.test", on="2026-02-01")
    order("both@example.test", on="2026-08-01")
    # The first minute of the day in Athens, still the day before in UTC.
    order("edge@example.test", on="2026-06-01T00:01")

    assert reached(topic, last_from="2026-06-01") == {"both", "edge"}
    assert reached(topic, last_from="2026-06-02") == {"both"}
    assert reached(topic, last_before="2026-06-01") == {"early"}
    assert reached(topic, last_before="2026-06-02") == {"early", "edge"}
    assert reached(topic, last_from="2026-02-01", last_before="2026-06-02") == {
        "early",
        "edge",
    }


def test_a_category_counts_with_those_below_it(topic):
    parent = ProductCategoryFactory.create(parent=None)
    child = ProductCategoryFactory.create(parent=parent)
    beside = ProductCategoryFactory.create(parent=None)
    for name in ("parent", "child", "beside", "refunded", "canceled"):
        subscriber(topic, f"{name}@example.test")
    line(order("parent@example.test"), parent)
    line(order("child@example.test"), child)
    line(order("beside@example.test"), beside)
    returned = order("refunded@example.test")
    line(returned, beside)
    line(returned, child, refunded_quantity=2)
    line(order("canceled@example.test", status=OrderStatus.CANCELED), child)

    assert reached(topic, category=parent.pk) == {"parent", "child"}
    assert reached(topic, category=child.pk) == {"child"}
    assert reached(topic, category=beside.pk) == {"beside", "refunded"}


def test_conditions_join_with_and_and_never_leave_the_topic(topic):
    category = ProductCategoryFactory.create(parent=None)
    others = SubscriptionTopicFactory(slug="other-news")
    for name, language, day in (
        ("ada", "el", "2026-08-01"),
        ("bob", "en", "2026-08-01"),
        ("eve", "el", "2026-02-01"),
        ("dan", "el", None),
    ):
        subscriber(topic, f"{name}@example.test", language=language)
        if day:
            line(order(f"{name}@example.test", on=day), category)
    # Meets every condition, on another topic, or unsubscribed.
    for on, status in ((others, "ACTIVE"), (topic, "UNSUBSCRIBED")):
        subscriber(on, f"out-{status}@example.test".lower(), status=status)
        line(order(f"out-{status}@example.test".lower()), category)
    conditions = {
        "language": ("el", {"ada", "eve", "dan"}),
        "bought": (True, {"ada", "bob", "eve"}),
        "last_from": ("2026-06-01", {"ada", "bob"}),
        "last_before": ("2026-12-01", {"ada", "bob", "eve"}),
        "category": (category.pk, {"ada", "bob", "eve"}),
    }

    for size in range(1, len(conditions) + 1):
        for names in combinations(conditions, size):
            part = {name: conditions[name][0] for name in names}
            assert reached(topic, **part) == set.intersection(
                *(conditions[name][1] for name in names)
            ), names


@pytest.mark.parametrize(
    "part",
    [
        [],
        None,
        {"where": "1=1"},
        {"language": "xx"},
        {"bought": "yes"},
        {"last_from": "yesterday"},
        {"category": 0},
        {"bought": False, "last_from": "2026-01-01"},
        {"bought": False, "category": 1},
        {"last_from": "2026-06-01", "last_before": "2026-06-01"},
    ],
)
def test_anything_else_is_refused_on_every_write(topic, part):
    campaign = campaign_of(topic)

    with pytest.raises(ValidationError):
        campaign_of(topic, part=part)
    campaign.part = part
    with pytest.raises(ValidationError):
        campaign.save(update_fields=["part"])

    assert NewsletterCampaign.objects.get().part == {}


class TestSending:
    def _refusal(self, campaign, sender) -> str:
        with pytest.raises(sending.SendRefused) as refused:
            sending.start(campaign.pk, staff=sender, seen=campaign.updated_at)
        assert refused.value.refusal == sending.Refusal.NOT_READY
        assert not CampaignRecipient.objects.exists()
        return refused.value.message

    def test_only_those_who_meet_the_conditions_are_written_down(
        self, topic, sender
    ):
        buyer = subscriber(topic, "ada@example.test")
        subscriber(topic, "bob@example.test")
        order("ada@example.test")
        campaign = campaign_of(topic, part={"bought": True})

        sending.start(campaign.pk, staff=sender, seen=campaign.updated_at)

        assert list(
            campaign.recipients.values_list("subscription_id", flat=True)
        ) == [buyer.pk]

    def test_a_condition_nobody_meets_stops_it(self, topic, sender):
        subscriber(topic, "ada@example.test")
        campaign = campaign_of(topic, part={"bought": True, "language": "el"})

        assert self._refusal(campaign, sender) == (
            "Nobody on the topic meets this condition: Has bought from the "
            "store."
        )

    def test_conditions_nobody_meets_together_stop_it(self, topic, sender):
        subscriber(topic, "ada@example.test", language="en")
        subscriber(topic, "bob@example.test", language="el")
        order("ada@example.test")
        campaign = campaign_of(topic, part={"bought": True, "language": "el"})

        assert self._refusal(campaign, sender) == (
            "Nobody on the topic meets all the conditions together."
        )

    def test_a_deleted_category_stays_named_and_stops_it(self, topic, sender):
        category = ProductCategoryFactory.create(parent=None)
        subscriber(topic, "ada@example.test")
        line(order("ada@example.test"), category)
        campaign = campaign_of(topic, part={"category": category.pk})
        assert readiness(campaign, audience_of(campaign)).blockers == []

        ProductCategory.objects.get(pk=category.pk).delete()

        assert self._refusal(campaign, sender) == (
            "The campaign is for whoever bought from a category that was "
            "deleted. Choose another category, or none."
        )
        [condition] = audience_of(campaign).conditions
        assert (condition.words, condition.count) == (
            "Has bought from a category that was deleted",
            0,
        )

    def test_a_schedule_reads_the_conditions_again_at_its_time(
        self, topic, sender
    ):
        subscriber(topic, "ada@example.test")
        campaign = campaign_of(topic, part={"bought": False})
        sending.schedule(
            campaign.pk,
            staff=sender,
            seen=campaign.updated_at,
            when=timezone.now() + timedelta(minutes=6),
        )
        NewsletterCampaign.objects.update(scheduled_for=timezone.now())
        order("ada@example.test")

        assert sending.start_scheduled(campaign.pk) == (
            "not started: INCOMPLETE"
        )
        campaign.refresh_from_db()
        assert (campaign.status, campaign.recipients.count()) == ("DRAFT", 0)

    def test_a_duplicate_keeps_the_conditions(self, topic, sender):
        campaign = campaign_of(topic, part={"bought": True})

        copy = sending.duplicate(campaign, staff=sender)

        copy.refresh_from_db()
        assert copy.part == {"bought": True}
